"""爆款视频复刻核心路由：接单开关、工作台信息、任务创建/预览/重试/删除与切片清理。"""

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
    DEFAULT_INTAKE_PAUSE_REASON,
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
from drama_studio.web.media_cache import _etag_matches, cached_file_response, ensure_video_poster
from drama_studio.dubbing import cleanup_old_dubbing_intermediates
from drama_studio.h3_client import MiniMaxH3Client, build_h3_worker_nodes
from drama_studio.remake_agent import (
    RemakeAgentError,
    close_orca_agent_session,
    get_auto_agent_status,
    is_closable_orca_session,
)
from drama_studio.remake_qa import get_qa_agent_status
from drama_studio.remake_store import (
    RemakePlan,
    backup_remake_db,
    cleanup_expired_sessions,
    cleanup_old_remake_intermediates,
    compute_remake_jobs_etag,
    count_users,
    create_product,
    create_remake_job,
    delete_remake_job,
    enrich_jobs_queue_eta,
    get_lan_ip,
    get_product,
    get_remake_job,
    get_remake_job_media_meta,
    list_product_presets,
    list_products,
    list_remake_jobs,
    remake_job_dir,
    resolve_product_image,
    resolve_product_preset,
    resolve_product_sfx,
    retry_remake_job,
    save_remake_plan,
)
from drama_studio.remake_worker import dispatch_remake_agent_analysis, worker_manager
from drama_studio.storage import probe_media

router = APIRouter()


class IntakeStateReq(BaseModel):
    paused: bool
    reason: str = ""


@router.get("/api/remake/intake")
def api_remake_get_intake() -> dict[str, Any]:
    return _load_intake_state()


@router.post("/api/remake/intake")
def api_remake_set_intake(
    req: IntakeStateReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    return _save_intake_state(paused=req.paused, reason=req.reason)


@router.get("/api/remake/info")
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


_JOBS_JSON_CACHE_LOCK = threading.Lock()
_JOBS_JSON_CACHE: dict[str, tuple[bytes, bytes]] = {}


@router.get("/api/remake/jobs")
def api_remake_list_jobs(
    request: Request,
    status: str | None = Query(default=None),
    submitter: str | None = Query(default=None),
    scope: str = Query(default="all"),
    owner_user_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=2000),
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    # 严格隔离：普通员工永远只能看自己创建的任务；管理员可看全部，也可按 mine 或指定员工筛选
    if user.get("role") != "admin":
        effective_owner: str | None = user["user_id"]
    elif scope == "mine":
        effective_owner = user["user_id"]
    elif owner_user_id:
        effective_owner = owner_user_id
    else:
        effective_owner = None

    gpu_slots = max(1, len(build_h3_worker_nodes()))
    etag = compute_remake_jobs_etag(
        status=status,
        submitter=submitter,
        owner_user_id=effective_owner,
        limit=limit,
        gpu_count=gpu_slots,
    )
    if _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "private, no-cache"},
        )

    import gzip as _gzip

    with _JOBS_JSON_CACHE_LOCK:
        cached_pair = _JOBS_JSON_CACHE.get(etag)

    if cached_pair is None:
        items = list_remake_jobs(
            status=status,
            submitter=submitter,
            owner_user_id=effective_owner,
            limit=limit,
        )
        enriched = enrich_jobs_queue_eta(items, gpu_count=gpu_slots)
        raw_bytes = json.dumps(enriched, ensure_ascii=False).encode("utf-8")
        gz_bytes = _gzip.compress(raw_bytes, compresslevel=5) if len(raw_bytes) >= 1024 else b""
        with _JOBS_JSON_CACHE_LOCK:
            if len(_JOBS_JSON_CACHE) >= 12:
                _JOBS_JSON_CACHE.clear()
            _JOBS_JSON_CACHE[etag] = (raw_bytes, gz_bytes)
    else:
        raw_bytes, gz_bytes = cached_pair

    accepts_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
    if accepts_gzip and gz_bytes and len(gz_bytes) < len(raw_bytes):
        return Response(
            content=gz_bytes,
            media_type="application/json",
            headers={
                "ETag": etag,
                "Cache-Control": "private, no-cache",
                "Content-Encoding": "gzip",
                "Vary": "Accept-Encoding",
            },
        )
    return Response(
        content=raw_bytes,
        media_type="application/json",
        headers={
            "ETag": etag,
            "Cache-Control": "private, no-cache",
        },
    )


@router.get("/api/remake/jobs/{job_id}")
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


@router.post("/api/remake/preview-video")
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


@router.post("/api/remake/jobs")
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
    product_action: str = Form("swap_product"),
    audio_mode: str = Form("auto"),
    audio_dedupe: bool = Form(True),
    save_to_library: bool = Form(False),
    auto_dubbing: bool = Form(False),
    auto_dub_bg_mode: str = Form("keep_all"),
    auto_dub_style: str = Form("solo_hook"),
    auto_dub_auto_script: bool = Form(True),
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
        clean_product_action = (
            product_action
            if product_action in ("swap_product", "keep_ref_product", "transforming_swap")
            else "swap_product"
        )
        prod_path: Path | None = None
        bound_sfx_path: Path | None = None
        bound_size_spec = ""
        if clean_product_action != "keep_ref_product":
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
        elif product_id.strip():
            # 沿用原片产品模式仍允许沿用已绑定的产品专属音效（如用户选了 product_sfx）
            bound_sfx_path = resolve_product_sfx(product_id.strip())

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
                product_action=clean_product_action,  # type: ignore[arg-type]
                auto_dubbing=bool(auto_dubbing),
                auto_dub_bg_mode=auto_dub_bg_mode,
                auto_dub_style=auto_dub_style,
                auto_dub_auto_script=bool(auto_dub_auto_script),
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


@router.post("/api/remake/jobs/{job_id}/plan")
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


@router.post("/api/remake/jobs/{job_id}/analyze")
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


@router.post("/api/remake/jobs/{job_id}/retry")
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


@router.delete("/api/remake/jobs/{job_id}")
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


class MaintenanceCleanupReq(BaseModel):
    retention_days: int = 7
    dry_run: bool = False


@router.post("/api/remake/maintenance/cleanup")
def api_remake_maintenance_cleanup(
    req: MaintenanceCleanupReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员执行历史已完成任务的中间切片与配音缓存无损归档清理（非 dry_run 时同步生成最新 SQLite 热备份）。"""
    try:
        keep_days = max(1, int(req.retention_days))
        expired_sessions = 0 if req.dry_run else cleanup_expired_sessions()
        backup_info = {} if req.dry_run else backup_remake_db(keep_days=7)
        res = cleanup_old_remake_intermediates(
            retention_days=keep_days,
            dry_run=req.dry_run,
        )
        dub_res = cleanup_old_dubbing_intermediates(
            retention_days=keep_days,
            dry_run=req.dry_run,
        )
        res["jobs_cleaned"] = int(res.get("jobs_cleaned", 0)) + int(dub_res.get("dubbing_done_cleaned", 0)) + int(
            dub_res.get("dubbing_abandoned_drafts_removed", 0)
        )
        res["files_removed"] = int(res.get("files_removed", 0)) + int(dub_res.get("dubbing_files_removed", 0))
        res["bytes_freed"] = int(res.get("bytes_freed", 0)) + int(dub_res.get("dubbing_bytes_freed", 0))
        res["mb_freed"] = round(int(res["bytes_freed"]) / (1024 * 1024), 2)
        res["expired_sessions_removed"] = expired_sessions
        res["db_backup_path"] = backup_info.get("backup_path", "")
        res.update(dub_res)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/remake/jobs/{job_id}/poster")
async def serve_remake_job_poster(
    job_id: str,
    request: Request,
    track: str = Query(default="sub"),
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    """返回 ~22KB 的视频首帧 JPEG 封面并启用本地 immutable 强缓存，避免成片库列表同时预拉 12 条 40MB 视频流。"""
    try:
        meta = get_remake_job_media_meta(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    _assert_job_access(meta, user)

    root = remake_job_dir(job_id).resolve()
    rel = ""
    if track == "ref" and meta["reference_video_rel"]:
        rel = meta["reference_video_rel"]
    elif track == "clean" and meta["output_clean_rel"]:
        rel = meta["output_clean_rel"]
    else:
        rel = meta["output_subtitled_rel"] or meta["output_clean_rel"] or meta["reference_video_rel"]
    if not rel:
        raise HTTPException(status_code=404, detail="尚未生成视频文件")
    video_file = (root / rel).resolve()
    if root not in video_file.parents or not video_file.is_file():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    poster = await asyncio.to_thread(
        ensure_video_poster,
        video_file,
        root / "posters",
        f"track_{track}",
        width=360,
    )
    if poster is None or not poster.is_file():
        raise HTTPException(status_code=404, detail="无法提取视频封面")
    return cached_file_response(request, poster, immutable=True, media_type="image/jpeg")


@router.get("/remake-files/{job_id}/{rel_path:path}")
def serve_remake_file(
    job_id: str,
    rel_path: str,
    request: Request,
    download: bool = Query(default=False),
    name: str = Query(default=""),
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    try:
        meta = get_remake_job_media_meta(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务文件不存在") from exc
    _assert_job_access(meta, user)
    root = remake_job_dir(job_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents:
        raise HTTPException(status_code=404, detail="任务文件不存在")
    if not target.is_file() and rel_path in ("posters/track_sub.jpg", "posters/track_clean.jpg", "posters/track_ref.jpg"):
        track_key = rel_path.split("track_", 1)[1].split(".", 1)[0]
        v_rel = (
            meta["reference_video_rel"]
            if track_key == "ref" and meta["reference_video_rel"]
            else meta["output_clean_rel"]
            if track_key == "clean" and meta["output_clean_rel"]
            else (meta["output_subtitled_rel"] or meta["output_clean_rel"] or meta["reference_video_rel"])
        )
        if v_rel and (root / v_rel).is_file():
            ensure_video_poster((root / v_rel).resolve(), root / "posters", f"track_{track_key}", width=360)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="任务文件不存在")
    dl_name = (name.strip() or target.name) if download else ""
    return cached_file_response(request, target, max_age=86400, download_name=dl_name)
