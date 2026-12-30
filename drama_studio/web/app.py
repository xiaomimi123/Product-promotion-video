"""本地轻量 Web 工作台 FastAPI 入口：生命周期管理、静态挂载、访问门禁中间件与模块化路由装配。"""

from __future__ import annotations

import asyncio
import gzip
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from drama_studio.config import ensure_base_dirs
from drama_studio.dubbing import init_dubbing_db, recover_interrupted_dubbing_jobs
from drama_studio.image_studio import image_studio_worker, init_image_studio_db
from drama_studio.remake_agent import RemakeAgentError
from drama_studio.remake_store import cleanup_expired_sessions, count_users, init_remake_db
from drama_studio.remake_worker import worker_manager
from drama_studio.sfx_gen import ensure_builtin_audio_library
from drama_studio.web.deps import (
    DEFAULT_INTAKE_PAUSE_REASON,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SEC,
    STATIC_DIR,
    _get_optional_user,
    _load_frontend_version,
    _load_intake_state,
    _save_intake_state,
)
from drama_studio.web.routes import auth as auth_routes
from drama_studio.web.routes import dubbing as dubbing_routes
from drama_studio.web.routes import feedback as feedback_routes
from drama_studio.web.routes import image_studio as image_studio_routes
from drama_studio.web.routes import products as products_routes
from drama_studio.web.routes import remake as remake_routes
from drama_studio.web.routes import studio as studio_routes

# 保持向后兼容导出（供 CLI 与测试 monkeypatch 直接访问）
INTAKE_STATE_FILE = STATIC_DIR / "intake_state.json"
_LOGIN_FAILURES = auth_routes._LOGIN_FAILURES
LOGIN_MAX_FAILURES = auth_routes.LOGIN_MAX_FAILURES
LOGIN_RATE_WINDOW_SEC = auth_routes.LOGIN_RATE_WINDOW_SEC
TASKS = studio_routes.TASKS

_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='8' fill='#111827'/>"
    "<polygon points='12,9 24,16 12,23' fill='#ffffff'/>"
    "</svg>"
)

_STUDIO_PROTECTED_PREFIXES = (
    "/api/meta",
    "/api/projects",
    "/api/tasks/",
    "/files/",
    "/library/",
)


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
        recover_interrupted_dubbing_jobs()
    except Exception:
        pass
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


@app.middleware("http")
async def _studio_auth_and_perf_middleware(request: Request, call_next):
    """访问门禁 + 静态模块版本强缓存 + JSON 接口 GZip 极速压缩（不触碰 video/mp4 Range 流）。"""
    path = request.url.path
    is_studio_page = path == "/studio"
    is_studio_api = any(path == p or path.startswith(p) for p in _STUDIO_PROTECTED_PREFIXES)
    if (is_studio_page or is_studio_api) and count_users() > 0:
        if _get_optional_user(request) is None:
            if is_studio_page:
                return RedirectResponse(url="/", status_code=302)
            return JSONResponse({"detail": "请先登录员工账号。"}, status_code=401)

    response = await call_next(request)

    # 1. 带 ?v=<version> 的静态 JS/CSS 模块开启浏览器 1 年 immutable 磁盘/内存强缓存（二次打开 0ms）；动态状态 JSON 禁强缓存
    if path.startswith("/static/") and response.status_code == 200:
        if path.endswith(("version.json", "intake_state.json")):
            response.headers["Cache-Control"] = "no-cache"
        elif "v" in request.query_params:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"

    # 2. 对 /api/* 的大体积 JSON 响应自动 GZip 压缩（850KB -> 52KB，缩小 16 倍），严格跳过流式媒体与已压缩响应
    if (
        path.startswith("/api/")
        and response.status_code == 200
        and "content-encoding" not in response.headers
        and "application/json" in response.headers.get("content-type", "")
        and "gzip" in request.headers.get("accept-encoding", "").lower()
        and hasattr(response, "body")
    ):
        raw_body = getattr(response, "body", b"")
        if isinstance(raw_body, (bytes, bytearray)) and len(raw_body) >= 1024:
            gz_body = gzip.compress(bytes(raw_body), compresslevel=5)
            if len(gz_body) < len(raw_body):
                headers = dict(response.headers)
                headers["content-encoding"] = "gzip"
                headers["content-length"] = str(len(gz_body))
                vary = headers.get("vary", "")
                headers["vary"] = f"{vary}, Accept-Encoding".strip(", ") if "accept-encoding" not in vary.lower() else vary
                return Response(
                    content=gz_body,
                    status_code=response.status_code,
                    headers=headers,
                    media_type=response.media_type,
                )

    return response


@app.get("/favicon.ico", include_in_schema=False)
def api_favicon() -> Response:
    return Response(
        content=_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/", response_class=HTMLResponse)
def index_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "remake.html").read_text(encoding="utf-8"))


@app.get("/studio", response_class=HTMLResponse)
def studio_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


for _router_mod in (
    auth_routes,
    products_routes,
    remake_routes,
    feedback_routes,
    image_studio_routes,
    dubbing_routes,
    studio_routes,
):
    app.include_router(_router_mod.router)
