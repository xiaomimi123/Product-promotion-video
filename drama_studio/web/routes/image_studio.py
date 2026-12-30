"""产品生图工坊路由（Ego Lite × Google Flow 电商套图与 3D 多角度四视图）。"""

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
from drama_studio.web.media_cache import cached_file_response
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
from drama_studio.image_studio import (
    build_image_job_zip_bytes,
    create_image_studio_job,
    delete_image_studio_job,
    enrich_image_jobs_queue_eta,
    get_image_studio_job,
    get_image_studio_status,
    image_studio_job_dir,
    image_studio_worker,
    list_image_studio_jobs,
    pause_image_studio_queue,
    regenerate_image_studio_item,
    resume_image_studio_queue,
    retry_image_studio_job,
    save_image_item_to_library,
    split_multiview_image_item,
)
from drama_studio.remake_store import get_product, resolve_product_image

router = APIRouter()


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


class PauseImageQueueReq(BaseModel):
    reason: str = ""


@router.get("/api/image-studio/status")
def api_image_studio_status(_user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    return get_image_studio_status()


@router.post("/api/image-studio/queue/resume")
def api_image_studio_resume_queue(_user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    """在本机 Ego Lite 完成 Google 登录或人机验证后，一键解除生图队列熔断并自动将受阻工单与后续排队单恢复续跑。"""
    return resume_image_studio_queue(requeue_needs_login=True)


@router.post("/api/image-studio/queue/pause")
def api_image_studio_pause_queue(
    req: PauseImageQueueReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员手动暂停产品生图后台出队（已提交任务仍安全保存在队列中）。"""
    pause_image_studio_queue(req.reason, auto_circuit_open=False)
    return get_image_studio_status()


@router.get("/api/image-studio/jobs")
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
    items = list_image_studio_jobs(
        owner_user_id=effective_owner,
        status=status or None,
        limit=limit,
    )
    return enrich_image_jobs_queue_eta(items)


@router.post("/api/image-studio/jobs")
async def api_image_studio_create_job(
    product_image: UploadFile | None = File(default=None),
    extra_images: list[UploadFile] = File(default=[]),
    zh_images: list[UploadFile] = File(default=[]),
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
    studio_mode: str = Form("suite"),
    clean_watermarks: bool = Form(True),
    unit_system: str = Form("dual"),
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    tmp_img: Path | None = None
    tmp_extras: list[Path] = []
    tmp_zh_files: list[tuple[Path, str]] = []
    try:
        src_path: Path | None = None
        clean_pid = (product_id or "").strip()
        final_name = (product_name or "").strip()
        final_size = (size_spec or "").strip()
        is_zh_to_en = (studio_mode or "").strip() == "zh_to_en"

        if is_zh_to_en and zh_images:
            for idx, z_up in enumerate(zh_images[:10], start=1):
                if z_up is not None and z_up.filename:
                    saved_z = await _save_upload_to_temp(z_up)
                    lbl = Path(z_up.filename).stem[:28] or f"图{idx:02d}"
                    tmp_zh_files.append((saved_z, lbl))
            if tmp_zh_files:
                src_path = tmp_zh_files[0][0]
                if not final_name:
                    final_name = tmp_zh_files[0][1]

        if src_path is None:
            if product_image is not None and product_image.filename:
                tmp_img = await _save_upload_to_temp(product_image)
                src_path = tmp_img
                if is_zh_to_en:
                    lbl = Path(product_image.filename).stem[:28] or "图01"
                    tmp_zh_files.append((tmp_img, lbl))
                    if not final_name:
                        final_name = lbl
            elif clean_pid:
                prod = get_product(clean_pid)
                src_path = resolve_product_image(clean_pid)
                if not final_name:
                    final_name = str(prod.get("name") or "")
                if not final_size:
                    final_size = str(prod.get("size_spec") or "")
                if is_zh_to_en and src_path is not None:
                    tmp_zh_files.append((src_path, final_name or "产品库原图"))

        if src_path is None or not src_path.exists():
            raise HTTPException(
                status_code=400,
                detail="请先上传至少 1 张需要转英文版的中文产品图（或从产品库选择商品）。"
                if is_zh_to_en
                else "请从产品库选择一款产品，或上传一张产品参考图。",
            )

        if not is_zh_to_en:
            for ex_up in (extra_images or [])[:2]:
                if ex_up is not None and ex_up.filename:
                    tmp_extras.append(await _save_upload_to_temp(ex_up))

        cat_list = ["zh_to_en"] if is_zh_to_en else [c.strip() for c in (categories or "").split(",") if c.strip()]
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
            target_language="en" if is_zh_to_en else target_language,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            multiview_style=multiview_style,
            back_detail_notes=back_detail_notes,
            extra_reference_images=tmp_extras,
            studio_mode="zh_to_en" if is_zh_to_en else "suite",
            zh_source_images=tmp_zh_files if is_zh_to_en else None,
            clean_watermarks=bool(clean_watermarks),
            unit_system=unit_system,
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
        for zp, _ in tmp_zh_files:
            if zp != src_path or tmp_img is not None:
                # 避免误删产品库原图（resolve_product_image 返回的持久化文件）
                if str(zp).startswith(tempfile.gettempdir()):
                    zp.unlink(missing_ok=True)


@router.post("/api/image-studio/jobs/{job_id}/retry")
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


@router.post("/api/image-studio/jobs/{job_id}/items/{item_id}/regenerate")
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


@router.post("/api/image-studio/jobs/{job_id}/items/{item_id}/split-views")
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


@router.post("/api/image-studio/jobs/{job_id}/items/{item_id}/save-to-library")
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


@router.get("/api/image-studio/jobs/{job_id}/download-zip")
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


@router.delete("/api/image-studio/jobs/{job_id}")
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


@router.get("/image-studio-files/{job_id}/{rel_path:path}")
def serve_image_studio_file(
    job_id: str,
    rel_path: str,
    request: Request,
    download: int = Query(default=0),
    name: str = Query(default=""),
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    try:
        job = get_image_studio_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _assert_image_job_access(job, user)
    root = image_studio_job_dir(job_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="图片文件不存在")
    dl_name = ((name or target.name).strip() or target.name) if download else ""
    return cached_file_response(request, target, immutable=not bool(download), max_age=86400, download_name=dl_name)
