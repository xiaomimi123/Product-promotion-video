"""视频配音工坊路由（本地 Kokoro-82M 真人英文 TTS + UVR5 保原产品声 + AI 看视频写脚本）。"""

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
from drama_studio.web.media_cache import cached_file_response, ensure_video_poster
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
from drama_studio.dubbing import (
    DubLineItem,
    create_dubbing_job,
    delete_dubbing_job,
    dispatch_dubbing_script_agent,
    dubbing_job_dir,
    get_dubbing_job,
    get_dubbing_status,
    list_dubbing_jobs,
    render_dubbing_job,
    save_dubbing_script,
    synthesize_preview_wav_bytes,
    update_dubbing_job,
)
from drama_studio.remake_agent import RemakeAgentError
from drama_studio.remake_store import get_remake_job, remake_job_dir

router = APIRouter()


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


@router.get("/api/dubbing/status")
def api_dubbing_status(_user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    return get_dubbing_status()


@router.get("/api/dubbing/jobs")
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


@router.get("/api/dubbing/jobs/{dub_id}")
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


@router.post("/api/dubbing/jobs")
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


@router.post("/api/dubbing/preview-line")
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


@router.post("/api/dubbing/jobs/{dub_id}/ai-script")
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


@router.put("/api/dubbing/jobs/{dub_id}/script")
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


@router.post("/api/dubbing/jobs/{dub_id}/render")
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


@router.delete("/api/dubbing/jobs/{dub_id}")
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


@router.get("/api/dubbing/jobs/{dub_id}/poster")
async def serve_dubbing_poster(
    dub_id: str,
    request: Request,
    track: str = Query(default="out"),
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    try:
        job = get_dubbing_job(dub_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="配音任务不存在") from exc
    _assert_dub_access(job, user)
    root = dubbing_job_dir(dub_id).resolve()
    rel = job.get("output_video_rel") if (track == "out" and job.get("output_video_rel")) else job.get("source_video_rel")
    if not rel:
        raise HTTPException(status_code=404, detail="视频不存在")
    video_file = (root / str(rel)).resolve()
    if root not in video_file.parents or not video_file.is_file():
        raise HTTPException(status_code=404, detail="视频不存在")
    poster = await asyncio.to_thread(
        ensure_video_poster,
        video_file,
        root / "posters",
        f"dub_{track}",
        width=360,
    )
    if poster is None or not poster.is_file():
        raise HTTPException(status_code=404, detail="无法提取配音封面")
    return cached_file_response(request, poster, immutable=True, media_type="image/jpeg")


@router.get("/dubbing-files/{dub_id}/{rel_path:path}")
def serve_dubbing_file(
    dub_id: str,
    rel_path: str,
    request: Request,
    download: int = Query(default=0),
    name: str = Query(default=""),
    user: dict[str, Any] = Depends(_require_user),
) -> Response:
    try:
        job = get_dubbing_job(dub_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="配音文件不存在") from exc
    _assert_dub_access(job, user)
    root = dubbing_job_dir(dub_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents:
        raise HTTPException(status_code=404, detail="配音文件不存在")
    if not target.is_file() and rel_path in ("posters/dub_out.jpg", "posters/dub_src.jpg"):
        is_out = rel_path.endswith("dub_out.jpg")
        v_rel = job.get("output_video_rel") if (is_out and job.get("output_video_rel")) else job.get("source_video_rel")
        if v_rel and (root / str(v_rel)).is_file():
            ensure_video_poster((root / str(v_rel)).resolve(), root / "posters", "dub_out" if is_out else "dub_src", width=360)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="配音文件不存在")
    dl_name = ((name or target.name).strip() or target.name) if download else ""
    return cached_file_response(request, target, max_age=86400, download_name=dl_name)
