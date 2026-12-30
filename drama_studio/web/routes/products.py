"""共享公司产品库、专属音效与产品预设图路由。"""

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
from drama_studio.web.media_cache import cached_file_response, ensure_product_thumbnail
from drama_studio.remake_store import (
    clear_product_sfx,
    create_product,
    delete_product,
    get_product,
    list_products,
    resolve_product_image,
    resolve_product_preset,
    resolve_product_sfx,
    set_product_sfx,
    update_product,
)

router = APIRouter()


class UpdateProductReq(BaseModel):
    name: str | None = None
    category: str | None = None
    size_spec: str | None = None


@router.get("/api/remake/products")
def api_list_products(_user: dict[str, Any] = Depends(_require_user)) -> list[dict[str, Any]]:
    return list_products()


@router.post("/api/remake/products")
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


@router.post("/api/remake/products/{product_id}/sfx")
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


@router.delete("/api/remake/products/{product_id}/sfx")
def api_delete_product_sfx(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        return clear_product_sfx(product_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/remake/products/{product_id}/sfx")
def serve_product_sfx(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> FileResponse:
    target = resolve_product_sfx(product_id)
    if target is None:
        raise HTTPException(status_code=404, detail="该产品尚未绑定专属音效")
    return FileResponse(str(target), media_type="audio/wav")


@router.patch("/api/remake/products/{product_id}")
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


@router.delete("/api/remake/products/{product_id}")
def api_delete_product(
    product_id: str,
    _user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        delete_product(product_id)
        return {"ok": True, "product_id": product_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/remake/products/{product_id}/image")
def serve_product_image(
    product_id: str,
    request: Request,
    thumb: int = Query(default=0),
    _user: dict[str, Any] = Depends(_require_user),
) -> Response:
    target = resolve_product_image(product_id)
    if target is None:
        raise HTTPException(status_code=404, detail="产品图片不存在")
    if thumb:
        target = ensure_product_thumbnail(target, max_side=280)
    return cached_file_response(request, target, max_age=86400)


@router.get("/api/remake/presets/{preset_id:path}")
def serve_product_preset(
    preset_id: str,
    request: Request,
    thumb: int = Query(default=0),
    _user: dict[str, Any] = Depends(_require_user),
) -> Response:
    target = resolve_product_preset(preset_id)
    if target is None:
        raise HTTPException(status_code=404, detail="产品预设图不存在")
    if thumb:
        target = ensure_product_thumbnail(target, max_side=280)
    return cached_file_response(request, target, max_age=86400)
