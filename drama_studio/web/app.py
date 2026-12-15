"""本地轻量 Web 审查工作台 FastAPI 后端（零大模型 API 依赖）。"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from drama_studio.analyzer import ingest_reference_video
from drama_studio.config import BGM_DIR, PORT, SFX_DIR, ensure_base_dirs
from drama_studio.demo import create_demo_project
from drama_studio.h3_client import H3_PRESETS, H3ConfigError, MiniMaxH3Client
from drama_studio.models import RenderSettings, Shot
from drama_studio.remake_store import (
    RemakePlan,
    create_product,
    create_remake_job,
    delete_product,
    delete_remake_job,
    get_lan_ip,
    get_remake_job,
    init_remake_db,
    list_product_presets,
    list_products,
    list_remake_jobs,
    remake_job_dir,
    resolve_product_image,
    resolve_product_preset,
    retry_remake_job,
    save_remake_plan,
    update_product,
)
from drama_studio.remake_worker import worker_manager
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
    project_dir,
    save_project,
    upsert_asset,
)
from drama_studio.tts import TTSConfigError, list_tts_providers, synthesize_project_audio

STATIC_DIR = Path(__file__).resolve().parent / "static"

@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    ensure_base_dirs()
    ensure_builtin_audio_library()
    init_remake_db()
    worker_manager.start()
    try:
        yield
    finally:
        worker_manager.stop()


app = FastAPI(
    title="AI 短剧带货流水线 · 本地审查工作台",
    version="0.1.0",
    lifespan=_lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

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
# 局域网极简复刻工作台 API（交单 / 排队进度 / 成片预览下载 / 方案提交）
# =====================================================================


class UpdateProductReq(BaseModel):
    name: str | None = None
    category: str | None = None


@app.get("/api/remake/info")
def api_remake_info(request: Request) -> dict[str, Any]:
    h3 = MiniMaxH3Client()
    lan_ip = get_lan_ip()
    port = request.url.port or PORT
    return {
        "lan_url": f"http://{lan_ip}:{port}",
        "h3_configured": h3.is_configured(),
        "products": list_products(),
        "product_presets": list_product_presets(),
    }


@app.get("/api/remake/products")
def api_list_products() -> list[dict[str, Any]]:
    return list_products()


@app.post("/api/remake/products")
async def api_create_product(
    file: UploadFile = File(...),
    name: str = Form(...),
    category: str = Form(""),
) -> dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="请上传产品图片。")
    tmp_path = await _save_upload_to_temp(file)
    try:
        return create_product(image_src=tmp_path, name=name, category=category)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


@app.patch("/api/remake/products/{product_id}")
def api_update_product(product_id: str, req: UpdateProductReq) -> dict[str, Any]:
    try:
        return update_product(product_id, name=req.name, category=req.category)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/remake/products/{product_id}")
def api_delete_product(product_id: str) -> dict[str, Any]:
    try:
        delete_product(product_id)
        return {"ok": True, "product_id": product_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/remake/products/{product_id}/image")
def serve_product_image(product_id: str) -> FileResponse:
    target = resolve_product_image(product_id)
    if target is None:
        raise HTTPException(status_code=404, detail="产品图片不存在")
    return FileResponse(str(target))


@app.get("/api/remake/jobs")
def api_remake_list_jobs(
    status: str | None = Query(default=None),
    submitter: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    return list_remake_jobs(status=status, submitter=submitter, limit=limit)


@app.get("/api/remake/jobs/{job_id}")
def api_remake_get_job(job_id: str) -> dict[str, Any]:
    try:
        return get_remake_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/remake/jobs")
async def api_remake_create_job(
    reference_video: UploadFile = File(...),
    product_image: UploadFile | None = File(None),
    product_id: str = Form(""),
    product_preset: str = Form(""),
    title: str = Form(""),
    submitter: str = Form("同事"),
    mode: str = Form("swap"),
    note: str = Form(""),
    save_to_library: bool = Form(False),
) -> dict[str, Any]:
    if not reference_video.filename:
        raise HTTPException(status_code=400, detail="请先上传需要复刻的参考视频。")

    tmp_video: Path | None = None
    tmp_prod: Path | None = None
    try:
        tmp_video = await _save_upload_to_temp(reference_video)
        prod_path: Path | None = None
        if product_image is not None and product_image.filename:
            tmp_prod = await _save_upload_to_temp(product_image)
            prod_path = tmp_prod
        elif product_id.strip():
            prod_path = resolve_product_image(product_id.strip())
            if prod_path is None:
                raise HTTPException(status_code=400, detail="选中的产品库图片不存在。")
        elif product_preset.strip():
            prod_path = resolve_product_preset(product_preset.strip())
            if prod_path is None:
                raise HTTPException(status_code=400, detail="选中的常用产品图不存在。")
        else:
            raise HTTPException(status_code=400, detail="请从产品库选择产品，或上传一张产品图。")

        job = create_remake_job(
            reference_video_src=tmp_video,
            product_image_src=prod_path,
            title=title or Path(reference_video.filename).stem,
            submitter=submitter,
            mode="remix" if mode == "remix" else "swap",
            note=note,
            save_to_product_library=False,
        )
        if save_to_library and tmp_prod is not None:
            create_product(
                image_src=tmp_prod,
                name=Path(product_image.filename or "新产品").stem,
            )
        worker_manager.trigger()
        return job
    finally:
        if tmp_video is not None:
            tmp_video.unlink(missing_ok=True)
        if tmp_prod is not None:
            tmp_prod.unlink(missing_ok=True)


@app.post("/api/remake/jobs/{job_id}/plan")
def api_remake_submit_plan(job_id: str, plan: RemakePlan) -> dict[str, Any]:
    try:
        updated = save_remake_plan(job_id, plan, queue_render=True)
        worker_manager.trigger()
        return updated
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/remake/jobs/{job_id}/retry")
def api_remake_retry_job(job_id: str) -> dict[str, Any]:
    try:
        updated = retry_remake_job(job_id)
        worker_manager.trigger()
        return updated
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/remake/jobs/{job_id}")
def api_remake_delete_job(job_id: str) -> dict[str, Any]:
    try:
        delete_remake_job(job_id)
        return {"ok": True, "job_id": job_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/remake/presets/{preset_id:path}")
def serve_product_preset(preset_id: str) -> FileResponse:
    target = resolve_product_preset(preset_id)
    if target is None:
        raise HTTPException(status_code=404, detail="产品预设图不存在")
    return FileResponse(str(target))


@app.get("/remake-files/{job_id}/{rel_path:path}")
def serve_remake_file(
    job_id: str,
    rel_path: str,
    download: bool = Query(default=False),
    name: str = Query(default=""),
) -> FileResponse:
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
    return {
        "projects": list_projects(),
        "audio_library": list_library_audio(),
        "tts_providers": list_tts_providers(),
        "h3": {
            "configured": h3.is_configured(),
            "presets": {k: v["label"] for k, v in H3_PRESETS.items()},
        },
    }


@app.get("/api/h3/status")
def api_h3_status(probe: bool = False) -> dict[str, Any]:
    h3 = MiniMaxH3Client()
    if not probe:
        return {
            "configured": h3.is_configured(),
            "online": None,
            "presets": {k: v["label"] for k, v in H3_PRESETS.items()},
        }
    try:
        return h3.probe_status()
    except H3ConfigError as exc:
        return {
            "configured": h3.is_configured(),
            "online": False,
            "error": str(exc),
            "presets": {k: v["label"] for k, v in H3_PRESETS.items()},
        }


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
