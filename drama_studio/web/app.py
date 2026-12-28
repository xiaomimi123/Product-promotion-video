"""本地轻量 Web 审查工作台 FastAPI 后端（零大模型 API 依赖）。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from drama_studio import config as ds_config
from drama_studio.analyzer import ingest_reference_video
from drama_studio.config import BGM_DIR, PORT, SFX_DIR, ensure_base_dirs
from drama_studio.demo import create_demo_project
from drama_studio.dubbing import (
    DubLineItem,
    create_dubbing_job,
    delete_dubbing_job,
    dispatch_dubbing_script_agent,
    dubbing_job_dir,
    get_dubbing_job,
    get_dubbing_status,
    init_dubbing_db,
    list_dubbing_jobs,
    render_dubbing_job,
    save_dubbing_script,
    synthesize_preview_wav_bytes,
    update_dubbing_job,
)
from drama_studio.h3_client import (
    H3_PRESETS,
    H3ConfigError,
    MiniMaxH3Client,
    build_h3_worker_nodes,
    probe_h3_cluster,
)
from drama_studio.image_studio import (
    build_image_job_zip_bytes,
    create_image_studio_job,
    delete_image_studio_job,
    get_image_studio_job,
    get_image_studio_status,
    image_studio_job_dir,
    image_studio_worker,
    init_image_studio_db,
    list_image_studio_jobs,
    regenerate_image_studio_item,
    retry_image_studio_job,
    save_image_item_to_library,
    split_multiview_image_item,
)
from drama_studio.models import RenderSettings, Shot
from drama_studio.remake_agent import (
    RemakeAgentError,
    close_orca_agent_session,
    get_auto_agent_status,
    is_closable_orca_session,
)
from drama_studio.remake_autofix import (
    dispatch_autofix_batch,
    get_autofix_status,
)
from drama_studio.remake_qa import (
    dispatch_qa_for_feedback,
    get_qa_agent_status,
)
from drama_studio.remake_store import (
    FEEDBACK_CATEGORY_LABELS,
    RemakePlan,
    authenticate_user,
    cleanup_expired_sessions,
    cleanup_old_remake_intermediates,
    clear_product_sfx,
    count_users,
    create_product,
    create_remake_feedback,
    create_remake_job,
    create_session,
    delete_product,
    delete_remake_feedback,
    delete_remake_job,
    delete_session,
    enrich_jobs_queue_eta,
    get_feedback_stats,
    get_lan_ip,
    get_product,
    get_remake_feedback,
    get_remake_job,
    get_user_by_session,
    init_remake_db,
    list_product_presets,
    list_products,
    list_remake_feedbacks,
    list_remake_jobs,
    list_users,
    mark_feedback_fixed,
    register_user,
    remake_job_dir,
    resolve_product_image,
    resolve_product_preset,
    resolve_product_sfx,
    retry_remake_feedback,
    retry_remake_job,
    save_remake_plan,
    set_product_sfx,
    update_own_profile,
    update_product,
    update_user_by_admin,
)
from drama_studio.remake_worker import dispatch_remake_agent_analysis, worker_manager
from drama_studio.renderer import render_project
from drama_studio.sfx_gen import ensure_builtin_audio_library
from drama_studio.storage import (
    attach_candidate_clip,
    attach_shot_audio,
    attach_shot_image,
    create_project,
    list_library_audio,
    list_projects,
    load_project,
    probe_media,
    project_dir,
    save_project,
    upsert_asset,
)
from drama_studio.tts import TTSConfigError, list_tts_providers, synthesize_project_audio

STATIC_DIR = Path(__file__).resolve().parent / "static"
INTAKE_STATE_FILE = STATIC_DIR / "intake_state.json"
DEFAULT_INTAKE_PAUSE_REASON = "当前排队任务较多，已临时暂停前端新任务接单；已有任务继续正常渲染，已完成成片可正常预览与下载。"


def _load_intake_state() -> dict[str, Any]:
    """读取单源前端接单开关（drama_studio/web/static/intake_state.json）。"""
    if not INTAKE_STATE_FILE.exists():
        return {"paused": False, "reason": "", "updated_at": ""}
    try:
        data = json.loads(INTAKE_STATE_FILE.read_text(encoding="utf-8"))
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

    state = {
        "paused": bool(paused),
        "reason": (reason or "").strip() or (DEFAULT_INTAKE_PAUSE_REASON if paused else ""),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    tmp = INTAKE_STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(INTAKE_STATE_FILE)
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

def _install_windows_asyncio_exception_filter() -> None:
    """静默过滤 Windows ProactorEventLoop 在浏览器拖动视频进度条或切页关闭连接时抛出的无害 WinError 10054/10053 堆栈噪音。"""
    if sys.platform != "win32":
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    orig_handler = loop.get_exception_handler()

    def _handler(lp: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            winerr = getattr(exc, "winerror", None)
            if winerr in (10053, 10054) or "_ProactorBasePipeTransport" in str(context.get("handle") or ""):
                return
        if orig_handler is not None:
            orig_handler(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(_handler)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _install_windows_asyncio_exception_filter()
    ensure_base_dirs()
    ensure_builtin_audio_library()
    init_remake_db()
    init_image_studio_db()
    init_dubbing_db()
    try:
        cleanup_expired_sessions()
    except Exception:
        pass
    worker_manager.start()
    image_studio_worker.start()
    try:
        yield
    finally:
        image_studio_worker.stop()
        worker_manager.stop()


app = FastAPI(
    title="AI 短剧带货流水线 · 本地审查工作台",
    version="0.1.0",
    lifespan=_lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='8' fill='#111827'/>"
    "<polygon points='12,9 24,16 12,23' fill='#ffffff'/>"
    "</svg>"
)


@app.get("/favicon.ico", include_in_schema=False)
def api_favicon() -> Response:
    return Response(
        content=_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )

# 内存后台任务表（用于轮询拉片/渲染进度，极简单进程）
TASKS: dict[str, dict[str, Any]] = {}


class CreateProjectReq(BaseModel):
    title: str
    project_id: str | None = None
    mode: str = "original"
    aspect_ratio: str = "9:16"
    product_brief: str = ""


class UpdateProjectMetaReq(BaseModel):
    title: str | None = None
    aspect_ratio: str | None = None
    product_brief: str | None = None
    hook_strategy: str | None = None
    compliance_notes: str | None = None
    render_settings: RenderSettings | None = None


class AddShotReq(BaseModel):
    beat: str = "setup"
    shot_type: str = "ai_clip"
    dialogue: str = ""
    camera_scale: str = "中景"
    camera_movement: str = "固定机位"
    visual_description: str = ""


class RenderReq(BaseModel):
    allow_placeholder: bool = False


class TTSReq(BaseModel):
    provider: str | None = None
    overwrite: bool = False
    shot_ids: list[str] | None = None


class H3GenerateReq(BaseModel):
    mode: str = "i2v"
    preset: str = "hd"
    total_frames: int | None = None
    seed: int = 0
    prompt_override: str = ""


@app.get("/", response_class=HTMLResponse)
def index_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "remake.html").read_text(encoding="utf-8"))


@app.get("/studio", response_class=HTMLResponse)
def studio_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


# =====================================================================
# 员工账号认证与会话管理（Cookie HttpOnly Session）
# =====================================================================

SESSION_COOKIE_NAME = "remake_session"
SESSION_MAX_AGE_SEC = 30 * 24 * 3600

# 登录接口防暴力破解滑动窗口限流（每 5 分钟同 IP+账号最多 8 次失败）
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


_STUDIO_PROTECTED_PREFIXES = (
    "/api/meta",
    "/api/projects",
    "/api/tasks/",
    "/files/",
    "/library/",
)


@app.middleware("http")
async def _studio_auth_middleware(request: Request, call_next):
    """当系统已启用员工账号体系（count_users > 0）时，同步保护 /studio 与短剧项目接口防止未登录直访。"""
    path = request.url.path
    is_studio_page = path == "/studio"
    is_studio_api = any(path == p or path.startswith(p) for p in _STUDIO_PROTECTED_PREFIXES)
    if (is_studio_page or is_studio_api) and count_users() > 0:
        if _get_optional_user(request) is None:
            if is_studio_page:
                return RedirectResponse(url="/", status_code=302)
            return JSONResponse({"detail": "请先登录员工账号。"}, status_code=401)
    return await call_next(request)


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


@app.get("/api/auth/me")
def api_auth_me(request: Request) -> dict[str, Any]:
    user = _get_optional_user(request)
    return {
        "authenticated": user is not None,
        "user": user,
        "has_users": count_users() > 0,
    }


@app.post("/api/auth/register")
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


@app.post("/api/auth/login")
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


@app.post("/api/auth/logout")
def api_auth_logout(request: Request) -> JSONResponse:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if token:
        delete_session(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@app.patch("/api/auth/me")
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


@app.get("/api/auth/users")
def api_admin_list_users(_admin: dict[str, Any] = Depends(_require_admin)) -> list[dict[str, Any]]:
    return list_users()


@app.post("/api/auth/users")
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


@app.patch("/api/auth/users/{user_id}")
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


# =====================================================================
# 局域网极简复刻工作台 API（交单 / 排队进度 / 成片预览下载 / 方案提交）
# =====================================================================


class UpdateProductReq(BaseModel):
    name: str | None = None
    category: str | None = None
    size_spec: str | None = None


class IntakeStateReq(BaseModel):
    paused: bool
    reason: str = ""


@app.get("/api/remake/intake")
def api_remake_get_intake() -> dict[str, Any]:
    return _load_intake_state()


@app.post("/api/remake/intake")
def api_remake_set_intake(
    req: IntakeStateReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    return _save_intake_state(paused=req.paused, reason=req.reason)


@app.get("/api/remake/info")
def api_remake_info(request: Request) -> dict[str, Any]:
    h3 = MiniMaxH3Client()
    lan_ip = get_lan_ip()
    port = request.url.port or PORT
    ver_info = _load_frontend_version()
    user = _get_optional_user(request)
    raw_agent = get_auto_agent_status()
    safe_agent = {
        "enabled": raw_agent["enabled"],
        "ready": raw_agent["ready"],
        "active": raw_agent["active"],
        "agent_id": raw_agent["agent_id"],
        "dispatch_mode": raw_agent["dispatch_mode"],
        "bot_name": raw_agent["bot_name"] if user is not None else "",
    }
    return {
        "lan_url": f"http://{lan_ip}:{port}" if user is not None else "",
        "frontend_version": ver_info.get("version", "0.0.0"),
        "max_video_duration_sec": int(max(0, round(ds_config.REMAKE_MAX_VIDEO_DURATION_SEC))),
        "intake": _load_intake_state(),
        "authenticated": user is not None,
        "has_users": count_users() > 0,
        "user": user,
        "h3_configured": h3.is_configured(),
        "auto_agent": safe_agent,
        "qa_agent": get_qa_agent_status() if user is not None else {"enabled": False, "active": False},
        "products": list_products() if user is not None else [],
        "product_presets": list_product_presets() if user is not None else [],
    }


@app.get("/api/remake/products")
def api_list_products(_user: dict[str, Any] = Depends(_require_user)) -> list[dict[str, Any]]:
    return list_products()


@app.post("/api/remake/products")
async def api_create_product(
    file: UploadFile = File(...),
    name: str = Form(...),
    category: str = Form(""),
    size_spec: str = Form(""),
    sfx_file: UploadFile | None = File(None),
    sfx_label: str = Form(""),
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="请上传产品图片。")
    tmp_path = await _save_upload_to_temp(file)
    tmp_sfx: Path | None = None
    try:
        if sfx_file is not None and sfx_file.filename:
            tmp_sfx = await _save_upload_to_temp(sfx_file)
        return create_product(
            image_src=tmp_path,
            name=name,
            category=category,
            sfx_src=tmp_sfx,
            sfx_label=sfx_label,
            size_spec=size_spec,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)
        if tmp_sfx is not None:
            tmp_sfx.unlink(missing_ok=True)


@app.post("/api/remake/products/{product_id}/sfx")
async def api_upload_product_sfx(
    product_id: str,
    file: UploadFile = File(...),
    label: str = Form(""),
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="请上传产品专属音效或短视频文件。")
    tmp_sfx = await _save_upload_to_temp(file)
    try:
        return set_product_sfx(product_id, tmp_sfx, label=label)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_sfx.unlink(missing_ok=True)


@app.delete("/api/remake/products/{product_id}/sfx")
def api_delete_product_sfx(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        return clear_product_sfx(product_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/remake/products/{product_id}/sfx")
def serve_product_sfx(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    target = resolve_product_sfx(product_id)
    if target is None:
        raise HTTPException(status_code=404, detail="该产品尚未绑定专属音效")
    return FileResponse(str(target), media_type="audio/wav")


@app.patch("/api/remake/products/{product_id}")
def api_update_product(
    product_id: str,
    req: UpdateProductReq,
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        return update_product(
            product_id,
            name=req.name,
            category=req.category,
            size_spec=req.size_spec,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/remake/products/{product_id}")
def api_delete_product(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        delete_product(product_id)
        return {"ok": True, "product_id": product_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/remake/products/{product_id}/image")
def serve_product_image(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    target = resolve_product_image(product_id)
    if target is None:
        raise HTTPException(status_code=404, detail="产品图片不存在")
    return FileResponse(str(target))


@app.get("/api/remake/jobs")
def api_remake_list_jobs(
    status: str | None = Query(default=None),
    submitter: str | None = Query(default=None),
    scope: str = Query(default="all"),
    owner_user_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=2000),
    user: dict[str, Any] = Depends(_require_user),
) -> list[dict[str, Any]]:
    # 严格隔离：普通员工永远只能看自己创建的任务；管理员可看全部，也可按 mine 或指定员工筛选
    if user.get("role") != "admin":
        effective_owner: str | None = user["user_id"]
    elif scope == "mine":
        effective_owner = user["user_id"]
    elif owner_user_id:
        effective_owner = owner_user_id
    else:
        effective_owner = None
    items = list_remake_jobs(
        status=status,
        submitter=submitter,
        owner_user_id=effective_owner,
        limit=limit,
    )
    gpu_slots = max(1, len(build_h3_worker_nodes()))
    return enrich_jobs_queue_eta(items, gpu_count=gpu_slots)


@app.get("/api/remake/jobs/{job_id}")
def api_remake_get_job(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_remake_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_job_access(job, user)
    return job


def _validate_reference_video_duration(video_path: Path) -> float:
    """校验上传参考视频的真实时长（ffprobe），超过配置上限（默认 30 秒，含 0.5 秒容器封装容差）时直接拦截。"""
    limit_sec = float(ds_config.REMAKE_MAX_VIDEO_DURATION_SEC)
    if limit_sec <= 0:
        return 0.0
    try:
        meta = probe_media(video_path)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="无法识别上传的视频文件，请确认文件未损坏且为常见视频格式（MP4 / MOV）。",
        ) from exc
    dur = float(meta.get("duration_sec") or 0.0)
    if dur > limit_sec + 0.5:
        limit_label = int(limit_sec) if limit_sec.is_integer() else round(limit_sec, 1)
        raise HTTPException(
            status_code=400,
            detail=f"参考视频时长为 {dur:.1f} 秒，超过 {limit_label} 秒限制，请先裁剪至 {limit_label} 秒以内再上传。",
        )
    return dur


@app.post("/api/remake/preview-video")
async def api_remake_preview_video(
    file: UploadFile = File(...),
    _user: dict[str, Any] = Depends(_require_user),
) -> Response:
    """将 Windows 浏览器无法本地解码的视频（如 H.265/HEVC、MOV、10-bit）快速转成轻量 H.264 预览流。"""
    if not file.filename:
        raise HTTPException(status_code=400, detail="请上传视频文件。")

    tmp_in = await _save_upload_to_temp(file)
    fd, tmp_out_name = tempfile.mkstemp(prefix="ds_prev_", suffix=".mp4")
    tmp_out = Path(tmp_out_name)
    try:
        # 关闭 mkstemp 占用的句柄，避免 Windows 上 FFmpeg 覆盖写入报权限拒绝
        import os

        os.close(fd)
        await asyncio.to_thread(_validate_reference_video_duration, tmp_in)

        def _transcode() -> bytes:
            cmd = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(tmp_in),
                "-t",
                "30",
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-vf",
                "scale='min(540,trunc(iw/2)*2)':-2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "26",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=45)
            if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
                raise RuntimeError(proc.stderr[-300:] or "FFmpeg 转码兼容预览失败")
            return tmp_out.read_bytes()

        data = await asyncio.to_thread(_transcode)
        return Response(content=data, media_type="video/mp4")
    except HTTPException:
        raise
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="视频预览转码超时，可直接提交制作。") from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"无法转码预览该视频：{exc}") from exc
    finally:
        tmp_in.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)


@app.post("/api/remake/jobs")
async def api_remake_create_job(
    reference_video: UploadFile = File(...),
    product_image: UploadFile | None = File(None),
    product_sfx: UploadFile | None = File(None),
    product_id: str = Form(""),
    product_preset: str = Form(""),
    title: str = Form(""),
    submitter: str = Form(""),
    mode: str = Form("swap"),
    note: str = Form(""),
    product_size_spec: str = Form(""),
    audio_mode: str = Form("auto"),
    audio_dedupe: bool = Form(True),
    save_to_library: bool = Form(False),
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    intake = _load_intake_state()
    if intake.get("paused"):
        raise HTTPException(
            status_code=503,
            detail=intake.get("reason") or DEFAULT_INTAKE_PAUSE_REASON,
        )
    if not reference_video.filename:
        raise HTTPException(status_code=400, detail="请先上传需要复刻的参考视频。")

    tmp_video: Path | None = None
    tmp_prod: Path | None = None
    tmp_sfx: Path | None = None
    try:
        tmp_video = await _save_upload_to_temp(reference_video)
        await asyncio.to_thread(_validate_reference_video_duration, tmp_video)
        prod_path: Path | None = None
        bound_sfx_path: Path | None = None
        bound_size_spec = ""
        if product_image is not None and product_image.filename:
            tmp_prod = await _save_upload_to_temp(product_image)
            prod_path = tmp_prod
        elif product_id.strip():
            pid = product_id.strip()
            prod_path = resolve_product_image(pid)
            if prod_path is None:
                raise HTTPException(status_code=400, detail="选中的产品库图片不存在。")
            bound_sfx_path = resolve_product_sfx(pid)
            try:
                bound_size_spec = str(get_product(pid).get("size_spec") or "").strip()
            except FileNotFoundError:
                bound_size_spec = ""
        elif product_preset.strip():
            prod_path = resolve_product_preset(product_preset.strip())
            if prod_path is None:
                raise HTTPException(status_code=400, detail="选中的常用产品图不存在。")
        else:
            raise HTTPException(status_code=400, detail="请从产品库选择产品，或上传一张产品图。")

        if product_sfx is not None and product_sfx.filename:
            tmp_sfx = await _save_upload_to_temp(product_sfx)
        effective_sfx_src = tmp_sfx if tmp_sfx is not None else bound_sfx_path
        effective_size_spec = product_size_spec.strip() or bound_size_spec

        effective_submitter = user["display_name"] or user["username"] or submitter or "同事"
        clean_audio_mode = (
            audio_mode if audio_mode in ("auto", "preserve_source", "product_sfx", "ai_generated") else "auto"
        )
        try:
            job = create_remake_job(
                reference_video_src=tmp_video,
                product_image_src=prod_path,
                title=title or Path(reference_video.filename).stem,
                submitter=effective_submitter,
                mode="remix" if mode == "remix" else "swap",
                note=note,
                save_to_product_library=False,
                owner_user_id=user["user_id"],
                audio_mode=clean_audio_mode,  # type: ignore[arg-type]
                audio_dedupe=bool(audio_dedupe),
                product_sfx_src=effective_sfx_src,
                product_size_spec=effective_size_spec,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if save_to_library and tmp_prod is not None:
            create_product(
                image_src=tmp_prod,
                name=Path(product_image.filename or "新产品").stem,
                sfx_src=tmp_sfx,
                size_spec=effective_size_spec,
            )
        worker_manager.trigger()
        return job
    finally:
        if tmp_video is not None:
            tmp_video.unlink(missing_ok=True)
        if tmp_prod is not None:
            tmp_prod.unlink(missing_ok=True)
        if tmp_sfx is not None:
            tmp_sfx.unlink(missing_ok=True)


@app.post("/api/remake/jobs/{job_id}/plan")
def api_remake_submit_plan(
    job_id: str,
    plan: RemakePlan,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_remake_job(job_id)
        _assert_job_access(job, user)
        updated = save_remake_plan(job_id, plan, queue_render=True)
        worker_manager.trigger()
        return updated
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/remake/jobs/{job_id}/analyze")
def api_remake_trigger_analyze(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    """手动触发或重新唤起本机 Orca 智能体对该任务拉片写词。"""
    try:
        job = get_remake_job(job_id)
        _assert_job_access(job, user)
        if job["status"] in ("preprocessing", "generating", "compositing"):
            raise HTTPException(status_code=400, detail="任务正在执行中，暂不可触发分析。")
        root = remake_job_dir(job_id)
        if not (root / "analysis_brief.md").exists():
            raise HTTPException(status_code=400, detail="任务尚未完成切镜预处理，无法启动智能体分析。")
        return dispatch_remake_agent_analysis(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RemakeAgentError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/remake/jobs/{job_id}/retry")
def api_remake_retry_job(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_remake_job(job_id)
        _assert_job_access(job, user)
        prev_sid = str(job.get("agent_session_id") or "").strip()
        if is_closable_orca_session(prev_sid):
            close_orca_agent_session(prev_sid, force_stop=True)
        updated = retry_remake_job(job_id)
        worker_manager.trigger()
        return updated
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/remake/jobs/{job_id}")
def api_remake_delete_job(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_remake_job(job_id)
        _assert_job_access(job, user)
        prev_sid = str(job.get("agent_session_id") or "").strip()
        if is_closable_orca_session(prev_sid):
            close_orca_agent_session(prev_sid, force_stop=True)
        delete_remake_job(job_id)
        return {"ok": True, "job_id": job_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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


@app.get("/api/remake/feedbacks")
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


@app.post("/api/remake/feedbacks")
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


@app.post("/api/remake/feedbacks/{feedback_id}/retry")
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


@app.post("/api/remake/feedbacks/{feedback_id}/fix")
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


@app.get("/api/remake/autofix/status")
def api_remake_autofix_status(
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员查看「自动修复运维员」定时配置、待修工单数与最近执行记录。"""
    return get_autofix_status()


@app.post("/api/remake/autofix/run")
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


class MaintenanceCleanupReq(BaseModel):
    retention_days: int = 7
    dry_run: bool = False


@app.post("/api/remake/maintenance/cleanup")
def api_remake_maintenance_cleanup(
    req: MaintenanceCleanupReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员执行历史已完成任务的中间切片无损归档清理（保留双母版成片、原片与质检拼图）。"""
    try:
        expired_sessions = 0 if req.dry_run else cleanup_expired_sessions()
        res = cleanup_old_remake_intermediates(
            retention_days=max(1, int(req.retention_days)),
            dry_run=req.dry_run,
        )
        res["expired_sessions_removed"] = expired_sessions
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/remake/feedbacks/{feedback_id}")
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


@app.get("/api/remake/presets/{preset_id:path}")
def serve_product_preset(
    preset_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    target = resolve_product_preset(preset_id)
    if target is None:
        raise HTTPException(status_code=404, detail="产品预设图不存在")
    return FileResponse(str(target))


# =====================================================================
# 产品生图工坊（Ego Lite × Google Flow Nano Banana 3 电商套图）
# =====================================================================


class RegenerateImageItemReq(BaseModel):
    prompt: str | None = None
    aspect_ratio: str | None = None


class SaveImageToLibraryReq(BaseModel):
    name: str = ""
    category: str = "AI产品图"
    size_spec: str = ""


def _assert_image_job_access(job: dict[str, Any], user: dict[str, Any]) -> None:
    if user.get("role") == "admin":
        return
    if job.get("owner_user_id") != user.get("user_id"):
        raise HTTPException(status_code=403, detail="无权访问其他员工提交的产品生图任务。")


@app.get("/api/image-studio/status")
def api_image_studio_status(_user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    return get_image_studio_status()


@app.get("/api/image-studio/jobs")
def api_image_studio_list_jobs(
    scope: str = Query(default="all"),
    owner_user_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
    user: dict[str, Any] = Depends(_require_user),
) -> list[dict[str, Any]]:
    # 严格账号隔离：普通员工永远只能看本人提交的套图；管理员可看全员，也支持按 mine 或指定员工 owner_user_id 分类筛选
    if user.get("role") != "admin":
        effective_owner: str | None = user["user_id"]
    elif scope == "mine":
        effective_owner = user["user_id"]
    elif owner_user_id:
        effective_owner = owner_user_id
    else:
        effective_owner = None
    return list_image_studio_jobs(
        owner_user_id=effective_owner,
        status=status or None,
        limit=limit,
    )


@app.post("/api/image-studio/jobs")
async def api_image_studio_create_job(
    product_image: UploadFile | None = File(default=None),
    extra_images: list[UploadFile] = File(default=[]),
    product_id: str = Form(""),
    product_name: str = Form(""),
    size_spec: str = Form(""),
    selling_points: str = Form(""),
    sku_specs: str = Form(""),
    categories: str = Form("main,intro,dimensions,scenarios,sku"),
    target_language: str = Form("en"),
    aspect_ratio: str = Form("auto"),
    resolution: str = Form("2K"),
    multiview_style: str = Form("ortho_4"),
    back_detail_notes: str = Form(""),
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    tmp_img: Path | None = None
    tmp_extras: list[Path] = []
    try:
        src_path: Path | None = None
        clean_pid = (product_id or "").strip()
        final_name = (product_name or "").strip()
        final_size = (size_spec or "").strip()

        if product_image is not None and product_image.filename:
            tmp_img = await _save_upload_to_temp(product_image)
            src_path = tmp_img
        elif clean_pid:
            prod = get_product(clean_pid)
            src_path = resolve_product_image(clean_pid)
            if not final_name:
                final_name = str(prod.get("name") or "")
            if not final_size:
                final_size = str(prod.get("size_spec") or "")

        if src_path is None or not src_path.exists():
            raise HTTPException(status_code=400, detail="请从产品库选择一款产品，或上传一张产品参考图。")

        for ex_up in (extra_images or [])[:2]:
            if ex_up is not None and ex_up.filename:
                tmp_extras.append(await _save_upload_to_temp(ex_up))

        cat_list = [c.strip() for c in (categories or "").split(",") if c.strip()]
        submitter = user.get("display_name") or user.get("username") or "同事"
        created = create_image_studio_job(
            source_image_src=src_path,
            owner_user_id=user["user_id"],
            submitter=submitter,
            product_name=final_name or "电商产品",
            product_id=clean_pid,
            size_spec=final_size,
            selling_points=selling_points,
            sku_specs=sku_specs,
            categories=cat_list,
            target_language=target_language,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            multiview_style=multiview_style,
            back_detail_notes=back_detail_notes,
            extra_reference_images=tmp_extras,
        )
        image_studio_worker.trigger()
        return created
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if tmp_img is not None:
            tmp_img.unlink(missing_ok=True)
        for p in tmp_extras:
            p.unlink(missing_ok=True)


@app.post("/api/image-studio/jobs/{job_id}/retry")
def api_image_studio_retry(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_image_studio_job(job_id)
        _assert_image_job_access(job, user)
        updated = retry_image_studio_job(job_id)
        image_studio_worker.trigger()
        return updated
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/image-studio/jobs/{job_id}/items/{item_id}/regenerate")
def api_image_studio_regenerate_item(
    job_id: str,
    item_id: str,
    req: RegenerateImageItemReq,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_image_studio_job(job_id)
        _assert_image_job_access(job, user)
        updated = regenerate_image_studio_item(
            job_id,
            item_id,
            prompt=req.prompt,
            aspect_ratio=req.aspect_ratio,
        )
        image_studio_worker.trigger()
        return updated
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/image-studio/jobs/{job_id}/items/{item_id}/split-views")
def api_image_studio_split_multiview(
    job_id: str,
    item_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    """将已完成生成的 2×2 3D 多角度四视图本地无损切分为 4 张独立正方形白底单视角高清图。"""
    try:
        job = get_image_studio_job(job_id)
        _assert_image_job_access(job, user)
        return split_multiview_image_item(job_id, item_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/image-studio/jobs/{job_id}/items/{item_id}/save-to-library")
def api_image_studio_save_to_library(
    job_id: str,
    item_id: str,
    req: SaveImageToLibraryReq,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_image_studio_job(job_id)
        _assert_image_job_access(job, user)
        return save_image_item_to_library(
            job_id,
            item_id,
            name=req.name,
            category=req.category,
            size_spec=req.size_spec,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/image-studio/jobs/{job_id}/download-zip")
def api_image_studio_download_zip(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    try:
        job = get_image_studio_job(job_id)
        _assert_image_job_access(job, user)
        data, filename = build_image_job_zip_bytes(job_id)
        quoted = quote(filename)
        return Response(
            content=data,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"},
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/image-studio/jobs/{job_id}")
def api_image_studio_delete_job(
    job_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_image_studio_job(job_id)
        _assert_image_job_access(job, user)
        delete_image_studio_job(job_id)
        return {"ok": True, "job_id": job_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/image-studio-files/{job_id}/{rel_path:path}")
def serve_image_studio_file(
    job_id: str,
    rel_path: str,
    download: int = Query(default=0),
    name: str = Query(default=""),
    user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    try:
        job = get_image_studio_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_image_job_access(job, user)
    root = image_studio_job_dir(job_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="图片文件不存在")
    if download:
        dl_name = (name or target.name).strip() or target.name
        return FileResponse(str(target), filename=dl_name)
    return FileResponse(str(target))


# =====================================================================
# 视频配音工坊（本地 ONNX CPU Kokoro-82M 真人英文 + UVR5 保产品声 + AI 写剧本）
# =====================================================================


class DubPreviewLineReq(BaseModel):
    text: str
    voice: str = "af_heart"
    speed: float = 1.0


class DubAiScriptReq(BaseModel):
    style: str = "solo_hook"
    product_brief: str = ""
    extra_instruction: str = ""


class DubSaveScriptReq(BaseModel):
    lines: list[DubLineItem] = []
    bg_mode: str | None = None
    duck_level: str | None = None
    voice_volume: float | None = None
    bg_volume: float | None = None
    burn_subtitles: bool | None = None
    product_brief: str | None = None
    script_style: str | None = None


def _assert_dub_access(job: dict[str, Any], user: dict[str, Any]) -> None:
    if user.get("role") == "admin":
        return
    if job.get("owner_user_id") != user.get("user_id"):
        raise HTTPException(status_code=403, detail="无权访问其他员工的视频配音项目。")


@app.get("/api/dubbing/status")
def api_dubbing_status(_user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    return get_dubbing_status()


@app.get("/api/dubbing/jobs")
def api_dubbing_list_jobs(
    scope: str = Query(default="all"),
    owner_user_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
    user: dict[str, Any] = Depends(_require_user),
) -> list[dict[str, Any]]:
    if user.get("role") != "admin":
        effective_owner: str | None = user["user_id"]
    elif scope == "mine":
        effective_owner = user["user_id"]
    elif owner_user_id:
        effective_owner = owner_user_id
    else:
        effective_owner = None
    return list_dubbing_jobs(owner_user_id=effective_owner, status=status or None, limit=limit)


@app.get("/api/dubbing/jobs/{dub_id}")
def api_dubbing_get_job(
    dub_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_dubbing_job(dub_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_dub_access(job, user)
    return job


@app.post("/api/dubbing/jobs")
async def api_dubbing_create_job(
    video_file: UploadFile | None = File(default=None),
    remake_job_id: str = Form(""),
    remake_track: str = Form("clean"),
    title: str = Form(""),
    product_brief: str = Form(""),
    bg_mode: str = Form("keep_all"),
    script_style: str = Form("solo_hook"),
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    tmp_vid: Path | None = None
    try:
        src_path: Path | None = None
        clean_rj = (remake_job_id or "").strip()
        final_title = (title or "").strip()
        final_brief = (product_brief or "").strip()

        if video_file is not None and video_file.filename:
            tmp_vid = await _save_upload_to_temp(video_file)
            src_path = tmp_vid
            if not final_title:
                final_title = Path(video_file.filename).stem[:40]
        elif clean_rj:
            rjob = get_remake_job(clean_rj)
            _assert_job_access(rjob, user)
            rdir = remake_job_dir(clean_rj)
            if remake_track == "sub" and rjob.get("output_subtitled_rel"):
                rel = rjob["output_subtitled_rel"]
            elif remake_track == "ref" and rjob.get("reference_video_rel"):
                rel = rjob["reference_video_rel"]
            else:
                rel = rjob.get("output_clean_rel") or rjob.get("output_subtitled_rel") or rjob.get("reference_video_rel") or ""
            if rel:
                cand = (rdir / rel).resolve()
                if cand.is_file():
                    src_path = cand
            if not final_title:
                final_title = f"{str(rjob.get('title') or clean_rj)[:36]} · 配音"
            if not final_brief:
                parts = [str(rjob.get("product_size_spec") or "").strip(), str(rjob.get("note") or "").strip()]
                final_brief = "；".join(p for p in parts if p)

        if src_path is None or not src_path.is_file():
            raise HTTPException(status_code=400, detail="请从成片库选择一条视频，或上传本地 MP4/MOV 视频。")

        submitter = user.get("display_name") or user.get("username") or "同事"
        created = await asyncio.to_thread(
            create_dubbing_job,
            src_path,
            owner_user_id=user["user_id"],
            submitter=submitter,
            title=final_title,
            source_remake_job_id=clean_rj,
            product_brief=final_brief,
            bg_mode="strip_vocals" if bg_mode == "strip_vocals" else ("mute_bg" if bg_mode == "mute_bg" else "keep_all"),
            script_style=script_style if script_style in ("solo_hook", "duo_dialogue", "problem_solution") else "solo_hook",
        )
        return created
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if tmp_vid is not None:
            tmp_vid.unlink(missing_ok=True)


@app.post("/api/dubbing/preview-line")
async def api_dubbing_preview_line(
    req: DubPreviewLineReq,
    _user: dict[str, Any] = Depends(_require_user),
) -> Response:
    try:
        wav_bytes, dur = await asyncio.to_thread(
            synthesize_preview_wav_bytes,
            req.text,
            voice=req.voice,
            speed=req.speed,
        )
        return Response(
            content=wav_bytes,
            media_type="audio/wav",
            headers={"X-Audio-Duration-Sec": str(dur), "Cache-Control": "no-store"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"试听语音合成失败：{exc}") from exc


@app.post("/api/dubbing/jobs/{dub_id}/ai-script")
def api_dubbing_ai_script(
    dub_id: str,
    req: DubAiScriptReq,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_dubbing_job(dub_id)
        _assert_dub_access(job, user)
        return dispatch_dubbing_script_agent(
            dub_id,
            style=req.style,
            product_brief=req.product_brief,
            extra_instruction=req.extra_instruction,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RemakeAgentError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/dubbing/jobs/{dub_id}/script")
def api_dubbing_save_script(
    dub_id: str,
    req: DubSaveScriptReq,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_dubbing_job(dub_id)
        _assert_dub_access(job, user)
        return save_dubbing_script(
            dub_id,
            lines=[ln.model_dump() for ln in req.lines],
            bg_mode=req.bg_mode,
            duck_level=req.duck_level,
            voice_volume=req.voice_volume,
            bg_volume=req.bg_volume,
            burn_subtitles=req.burn_subtitles,
            product_brief=req.product_brief,
            script_style=req.script_style,
            from_agent=False,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/dubbing/jobs/{dub_id}/render")
def api_dubbing_render(
    dub_id: str,
    background_tasks: BackgroundTasks,
    req: DubSaveScriptReq | None = None,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_dubbing_job(dub_id)
        _assert_dub_access(job, user)
        if job.get("status") == "rendering":
            return job
        if req is not None:
            job = save_dubbing_script(
                dub_id,
                lines=[ln.model_dump() for ln in req.lines],
                bg_mode=req.bg_mode,
                duck_level=req.duck_level,
                voice_volume=req.voice_volume,
                bg_volume=req.bg_volume,
                burn_subtitles=req.burn_subtitles,
                product_brief=req.product_brief,
                script_style=req.script_style,
                from_agent=False,
            )
        if not (job.get("lines") or []):
            raise ValueError("请至少填写 1 条英文配音台词，或先点「AI 看视频写英文脚本」。")
        started = update_dubbing_job(
            dub_id,
            status="rendering",
            progress_text="已提交配音合成任务（本地 CPU 极速处理，0 显卡占用）...",
            error_text="",
        )

        def _bg_render() -> None:
            try:
                render_dubbing_job(dub_id)
            except Exception:
                pass

        background_tasks.add_task(_bg_render)
        return started
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/dubbing/jobs/{dub_id}")
def api_dubbing_delete(
    dub_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_dubbing_job(dub_id)
        _assert_dub_access(job, user)
        delete_dubbing_job(dub_id)
        return {"ok": True, "dub_id": dub_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/dubbing-files/{dub_id}/{rel_path:path}")
def serve_dubbing_file(
    dub_id: str,
    rel_path: str,
    download: int = Query(default=0),
    name: str = Query(default=""),
    user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    try:
        job = get_dubbing_job(dub_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="配音文件不存在") from exc
    _assert_dub_access(job, user)
    root = dubbing_job_dir(dub_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="配音文件不存在")
    if download:
        dl_name = (name or target.name).strip() or target.name
        return FileResponse(str(target), filename=dl_name)
    return FileResponse(str(target))


@app.get("/remake-files/{job_id}/{rel_path:path}")
def serve_remake_file(
    job_id: str,
    rel_path: str,
    download: bool = Query(default=False),
    name: str = Query(default=""),
    user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    try:
        job = get_remake_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务文件不存在") from exc
    _assert_job_access(job, user)
    root = remake_job_dir(job_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="任务文件不存在")
    if download:
        dl_name = name.strip() or target.name
        return FileResponse(str(target), filename=dl_name)
    return FileResponse(str(target))


@app.get("/api/meta")
def api_meta() -> dict[str, Any]:
    h3 = MiniMaxH3Client()
    ver_info = _load_frontend_version()
    return {
        "frontend_version": ver_info.get("version", "0.0.0"),
        "projects": list_projects(),
        "audio_library": list_library_audio(),
        "tts_providers": list_tts_providers(),
        "h3": {
            "configured": h3.is_configured(),
            "presets": {k: v["label"] for k, v in H3_PRESETS.items()},
        },
    }


@app.get("/api/h3/status")
def api_h3_status(request: Request, probe: bool = False) -> dict[str, Any]:
    nodes = build_h3_worker_nodes()
    configured = any(n.client.is_configured() for n in nodes)
    if not probe:
        return {
            "configured": configured,
            "online": None,
            "nodes_total": len(nodes),
            "nodes_online": None,
            "presets": {k: v["label"] for k, v in H3_PRESETS.items()},
        }
    res = probe_h3_cluster(nodes)
    # 未登录请求仅返回聚合在线状态，不暴露内网算力节点 IP 与内部报错细节
    if count_users() > 0 and _get_optional_user(request) is None:
        return {
            "configured": res["configured"],
            "online": res["online"],
            "nodes_total": res["nodes_total"],
            "nodes_online": res["nodes_online"],
            "presets": res["presets"],
        }
    return res


@app.get("/api/projects")
def api_list_projects() -> list[dict[str, Any]]:
    return list_projects()


@app.post("/api/projects")
def api_create_project(req: CreateProjectReq) -> dict[str, Any]:
    try:
        proj = create_project(
            title=req.title,
            project_id=req.project_id,
            mode=req.mode,
            aspect_ratio=req.aspect_ratio,
            product_brief=req.product_brief,
        )
        return proj.model_dump()
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/projects/demo")
def api_create_demo() -> dict[str, Any]:
    proj = create_demo_project(project_id="demo_coffee_twist", overwrite=True)
    return proj.model_dump()


@app.get("/api/projects/{project_id}")
def api_get_project(project_id: str) -> dict[str, Any]:
    try:
        return load_project(project_id).model_dump()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.patch("/api/projects/{project_id}")
def api_update_project(project_id: str, req: UpdateProjectMetaReq) -> dict[str, Any]:
    try:
        proj = load_project(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if req.title is not None:
        proj.title = req.title
    if req.aspect_ratio in ("9:16", "16:9"):
        proj.aspect_ratio = req.aspect_ratio  # type: ignore[assignment]
    if req.product_brief is not None:
        proj.product_brief = req.product_brief
    if req.hook_strategy is not None:
        proj.hook_strategy = req.hook_strategy
    if req.compliance_notes is not None:
        proj.compliance_notes = req.compliance_notes
    if req.render_settings is not None:
        proj.render_settings = req.render_settings

    save_project(proj)
    return proj.model_dump()


@app.post("/api/projects/{project_id}/shots")
def api_add_shot(project_id: str, req: AddShotReq) -> dict[str, Any]:
    proj = load_project(project_id)
    next_order = (max((s.order for s in proj.shots), default=0)) + 1
    existing_ids = {s.shot_id for s in proj.shots}
    n = next_order
    while f"S{n:02d}" in existing_ids:
        n += 1
    shot = Shot(
        shot_id=f"S{n:02d}",
        order=next_order,
        beat=req.beat,  # type: ignore[arg-type]
        shot_type=req.shot_type,  # type: ignore[arg-type]
        dialogue=req.dialogue,
        camera_scale=req.camera_scale,
        camera_movement=req.camera_movement,
        visual_description=req.visual_description,
    )
    proj.shots.append(shot)
    save_project(proj)
    return shot.model_dump()


@app.patch("/api/projects/{project_id}/shots/{shot_id}")
def api_update_shot(project_id: str, shot_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    proj = load_project(project_id)
    shot = next((s for s in proj.shots if s.shot_id == shot_id), None)
    if shot is None:
        raise HTTPException(status_code=404, detail=f"找不到分镜 {shot_id}")

    allowed_fields = {
        "order",
        "beat",
        "shot_type",
        "duration_sec",
        "camera_scale",
        "camera_movement",
        "visual_description",
        "dialogue",
        "speaker",
        "voice_id",
        "emotion",
        "subtitle_override",
        "highlight_words",
        "first_frame_prompt",
        "i2v_prompt",
        "t2v_prompt",
        "audio_mode",
        "video_audio_volume",
        "selected_clip_id",
        "trim_start_sec",
        "trim_end_sec",
        "speed_mode",
        "transition_out",
        "transition_duration_sec",
        "sfx_name",
        "review_note",
        "status",
    }
    data = shot.model_dump()
    for k, v in updates.items():
        if k in allowed_fields:
            data[k] = v
    updated_shot = Shot.model_validate(data)
    proj.shots = [updated_shot if s.shot_id == shot_id else s for s in proj.shots]
    save_project(proj)
    return updated_shot.model_dump()


@app.delete("/api/projects/{project_id}/shots/{shot_id}")
def api_delete_shot(project_id: str, shot_id: str) -> dict[str, Any]:
    proj = load_project(project_id)
    proj.shots = [s for s in proj.shots if s.shot_id != shot_id]
    for idx, s in enumerate(sorted(proj.shots, key=lambda x: x.order), start=1):
        s.order = idx
    save_project(proj)
    return {"ok": True, "shot_count": len(proj.shots)}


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


@app.post("/api/projects/{project_id}/reference")
async def api_upload_reference(
    project_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    source_url: str = Form(""),
    skip_asr: bool = Form(False),
) -> dict[str, Any]:
    tmp_path = await _save_upload_to_temp(file)
    task_id = f"ingest_{uuid.uuid4().hex[:8]}"
    TASKS[task_id] = {"task_id": task_id, "type": "ingest", "status": "running", "detail": "正在切镜抽帧与转写..."}

    def _run() -> None:
        try:
            ref = ingest_reference_video(project_id, tmp_path, source_url=source_url, skip_asr=skip_asr)
            TASKS[task_id] = {
                "task_id": task_id,
                "type": "ingest",
                "status": "done",
                "detail": f"拉片完成：检测到 {len(ref.shots)} 个镜头（{ref.duration_sec:.1f}s），现在可以让 AI 帮你深度分析并二创分镜。",
                "result": ref.model_dump(),
            }
        except Exception as exc:
            TASKS[task_id] = {"task_id": task_id, "type": "ingest", "status": "failed", "detail": str(exc)}
        finally:
            tmp_path.unlink(missing_ok=True)

    background_tasks.add_task(_run)
    return TASKS[task_id]


@app.post("/api/projects/{project_id}/assets")
async def api_upload_asset(
    project_id: str,
    name: str = Form(...),
    asset_type: str = Form("character"),
    description: str = Form(""),
    prompt_tags: str = Form(""),
    file: UploadFile | None = File(None),
) -> dict[str, Any]:
    tmp_path: Path | None = None
    try:
        if file is not None and file.filename:
            tmp_path = await _save_upload_to_temp(file)
        item = upsert_asset(
            project_id=project_id,
            name=name,
            asset_type=asset_type,
            description=description,
            prompt_tags=prompt_tags,
            source_image=tmp_path,
        )
        return item.model_dump()
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


@app.post("/api/projects/{project_id}/shots/{shot_id}/clip")
async def api_upload_clip(
    project_id: str,
    shot_id: str,
    file: UploadFile = File(...),
    label: str = Form(""),
) -> dict[str, Any]:
    tmp_path = await _save_upload_to_temp(file)
    try:
        cand = attach_candidate_clip(project_id, shot_id, tmp_path, label=label)
        return cand.model_dump()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/api/projects/{project_id}/shots/{shot_id}/audio")
async def api_upload_audio(
    project_id: str,
    shot_id: str,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    tmp_path = await _save_upload_to_temp(file)
    try:
        rel, dur = attach_shot_audio(project_id, shot_id, tmp_path)
        return {"audio_path": rel, "audio_duration_sec": dur}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/api/projects/{project_id}/shots/{shot_id}/image")
async def api_upload_shot_image(
    project_id: str,
    shot_id: str,
    kind: str = Form("first_frame"),
    file: UploadFile = File(...),
) -> dict[str, Any]:
    tmp_path = await _save_upload_to_temp(file)
    try:
        rel = attach_shot_image(project_id, shot_id, tmp_path, kind=kind)
        return {"path": rel, "kind": kind}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/api/projects/{project_id}/shots/{shot_id}/h3-generate")
def api_h3_generate_shot(
    project_id: str,
    shot_id: str,
    req: H3GenerateReq,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    # 提交前先同步校验分镜与首帧图/提示词是否完整，参数错误立刻返回 400
    h3 = MiniMaxH3Client()
    if not h3.is_configured():
        raise HTTPException(status_code=400, detail="尚未配置副机 H3_API_KEY，请在 .env 中填入密钥。")
    try:
        proj = load_project(project_id)
        shot = next((s for s in proj.shots if s.shot_id == shot_id), None)
        if shot is None:
            raise ValueError(f"找不到分镜 {shot_id}")
        h3.build_shot_payload(
            project=proj,
            shot=shot,
            mode=req.mode,
            preset=req.preset,
            total_frames=req.total_frames,
            seed=req.seed,
            prompt_override=req.prompt_override,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    task_id = f"h3_{shot_id}_{uuid.uuid4().hex[:6]}"
    TASKS[task_id] = {
        "task_id": task_id,
        "type": "h3_generate",
        "shot_id": shot_id,
        "status": "running",
        "detail": f"准备提交 {shot_id} 到副机 MiniMax H3...",
    }

    def _run() -> None:
        try:
            res = h3.generate_for_shot(
                project_id=project_id,
                shot_id=shot_id,
                mode=req.mode,
                preset=req.preset,
                total_frames=req.total_frames,
                seed=req.seed,
                prompt_override=req.prompt_override,
                on_progress=lambda msg: TASKS[task_id].update({"detail": msg}),
            )
            cand = res["candidate"]
            TASKS[task_id] = {
                "task_id": task_id,
                "type": "h3_generate",
                "shot_id": shot_id,
                "status": "done",
                "detail": (
                    f"{shot_id} 副机 H3 生成完成并已挂靠！"
                    f"（{cand['width']}×{cand['height']}，耗时 {res['elapsed_sec']}s）"
                ),
                "result": res,
            }
        except Exception as exc:
            TASKS[task_id] = {
                "task_id": task_id,
                "type": "h3_generate",
                "shot_id": shot_id,
                "status": "failed",
                "detail": str(exc),
            }

    background_tasks.add_task(_run)
    return TASKS[task_id]


@app.post("/api/projects/{project_id}/tts")
def api_run_tts(project_id: str, req: TTSReq) -> dict[str, Any]:
    try:
        return synthesize_project_audio(
            project_id,
            provider=req.provider,
            shot_ids=req.shot_ids,
            overwrite=req.overwrite,
        )
    except TTSConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/render")
def api_render(project_id: str, req: RenderReq, background_tasks: BackgroundTasks) -> dict[str, Any]:
    task_id = f"render_{uuid.uuid4().hex[:8]}"
    TASKS[task_id] = {"task_id": task_id, "type": "render", "status": "running", "detail": "FFmpeg 正在自动对齐剪辑与合成成片..."}

    def _run() -> None:
        try:
            res = render_project(project_id, allow_placeholder=req.allow_placeholder)
            TASKS[task_id] = {
                "task_id": task_id,
                "type": "render",
                "status": "done",
                "detail": f"成片渲染完成！（{res['width']}x{res['height']}，{res['duration_sec']:.1f}s）",
                "result": res,
            }
        except Exception as exc:
            TASKS[task_id] = {"task_id": task_id, "type": "render", "status": "failed", "detail": str(exc)}

    background_tasks.add_task(_run)
    return TASKS[task_id]


@app.get("/api/tasks/{task_id}")
def api_task_status(task_id: str) -> dict[str, Any]:
    task = TASKS.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="找不到任务")
    return task


@app.get("/files/{project_id}/{rel_path:path}")
def serve_project_file(project_id: str, rel_path: str) -> FileResponse:
    root = project_dir(project_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(str(target))


@app.get("/library/{kind}/{filename}")
def serve_library_file(kind: str, filename: str) -> FileResponse:
    base = BGM_DIR if kind == "bgm" else SFX_DIR
    target = (base / filename).resolve()
    if base.resolve() not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="素材不存在")
    return FileResponse(str(target))
