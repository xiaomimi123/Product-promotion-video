"""兼容保留的 AI 短剧分镜审查台（/studio）与算力探活路由。"""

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
from drama_studio.analyzer import ingest_reference_video
from drama_studio.demo import create_demo_project
from drama_studio.h3_client import (
    H3_PRESETS,
    H3ConfigError,
    MiniMaxH3Client,
    build_h3_worker_nodes,
    probe_h3_cluster,
)
from drama_studio.models import RenderSettings, Shot
from drama_studio.remake_store import count_users
from drama_studio.renderer import render_project
from drama_studio.storage import (
    attach_candidate_clip,
    attach_shot_audio,
    attach_shot_image,
    create_project,
    list_library_audio,
    list_projects,
    load_project,
    project_dir,
    save_project,
    upsert_asset,
)
from drama_studio.tts import TTSConfigError, list_tts_providers, synthesize_project_audio

router = APIRouter()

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


@router.get("/api/meta")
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


@router.get("/api/h3/status")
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


@router.get("/api/projects")
def api_list_projects() -> list[dict[str, Any]]:
    return list_projects()


@router.post("/api/projects")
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


@router.post("/api/projects/demo")
def api_create_demo() -> dict[str, Any]:
    proj = create_demo_project(project_id="demo_coffee_twist", overwrite=True)
    return proj.model_dump()


@router.get("/api/projects/{project_id}")
def api_get_project(project_id: str) -> dict[str, Any]:
    try:
        return load_project(project_id).model_dump()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/api/projects/{project_id}")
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


@router.post("/api/projects/{project_id}/shots")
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


@router.patch("/api/projects/{project_id}/shots/{shot_id}")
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


@router.delete("/api/projects/{project_id}/shots/{shot_id}")
def api_delete_shot(project_id: str, shot_id: str) -> dict[str, Any]:
    proj = load_project(project_id)
    proj.shots = [s for s in proj.shots if s.shot_id != shot_id]
    for idx, s in enumerate(sorted(proj.shots, key=lambda x: x.order), start=1):
        s.order = idx
    save_project(proj)
    return {"ok": True, "shot_count": len(proj.shots)}


@router.post("/api/projects/{project_id}/reference")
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


@router.post("/api/projects/{project_id}/assets")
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


@router.post("/api/projects/{project_id}/shots/{shot_id}/clip")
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


@router.post("/api/projects/{project_id}/shots/{shot_id}/audio")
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


@router.post("/api/projects/{project_id}/shots/{shot_id}/image")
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


@router.post("/api/projects/{project_id}/shots/{shot_id}/h3-generate")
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


@router.post("/api/projects/{project_id}/tts")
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


@router.post("/api/projects/{project_id}/render")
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


@router.get("/api/tasks/{task_id}")
def api_task_status(task_id: str) -> dict[str, Any]:
    task = TASKS.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="找不到任务")
    return task


@router.get("/files/{project_id}/{rel_path:path}")
def serve_project_file(project_id: str, rel_path: str) -> FileResponse:
    root = project_dir(project_id).resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(str(target))


@router.get("/library/{kind}/{filename}")
def serve_library_file(kind: str, filename: str) -> FileResponse:
    base = BGM_DIR if kind == "bgm" else SFX_DIR
    target = (base / filename).resolve()
    if base.resolve() not in target.parents or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="素材不存在")
    return FileResponse(str(target))
