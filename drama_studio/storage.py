"""项目目录管理、原子持久化与媒体探测工具。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

from drama_studio.config import BGM_DIR, PROJECTS_DIR, SFX_DIR, ensure_base_dirs
from drama_studio.models import (
    AssetItem,
    CandidateClip,
    StoryboardProject,
    utc_now_iso,
)

PROJECT_SUBDIRS = (
    "reference",
    "reference/frames",
    "assets",
    "first_frames",
    "blockouts",
    "clips",
    "audio",
    "output",
)


def slugify_project_id(raw: str) -> str:
    """将用户输入清洗为安全目录名（允许中英文、数字、横线与下划线）。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", raw.strip()).strip("-_")
    if not cleaned:
        cleaned = f"project-{uuid.uuid4().hex[:6]}"
    return cleaned[:64]


def project_dir(project_id: str) -> Path:
    ensure_base_dirs()
    p = (PROJECTS_DIR / project_id).resolve()
    if PROJECTS_DIR.resolve() not in p.parents:
        raise ValueError(f"非法的 project_id: {project_id}")
    return p


def storyboard_path(project_id: str) -> Path:
    return project_dir(project_id) / "storyboard.json"


def ensure_project_dirs(project_id: str) -> Path:
    root = project_dir(project_id)
    root.mkdir(parents=True, exist_ok=True)
    for sub in PROJECT_SUBDIRS:
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def list_projects() -> list[dict[str, Any]]:
    ensure_base_dirs()
    results: list[dict[str, Any]] = []
    for child in sorted(PROJECTS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not child.is_dir():
            continue
        sb = child / "storyboard.json"
        if not sb.exists():
            continue
        try:
            proj = StoryboardProject.model_validate_json(sb.read_text(encoding="utf-8"))
            clips_ready = sum(1 for s in proj.shots if s.selected_candidate() is not None)
            audio_ready = sum(
                1 for s in proj.shots if s.audio_path or s.audio_mode in ("keep_video_audio", "mute")
            )
            results.append(
                {
                    "project_id": proj.project_id,
                    "title": proj.title,
                    "mode": proj.mode,
                    "aspect_ratio": proj.aspect_ratio,
                    "shot_count": len(proj.shots),
                    "clips_ready": clips_ready,
                    "audio_ready": audio_ready,
                    "last_output_video": proj.last_output_video,
                    "updated_at": proj.updated_at,
                }
            )
        except Exception:
            continue
    return results


def load_project(project_id: str) -> StoryboardProject:
    sb = storyboard_path(project_id)
    if not sb.exists():
        raise FileNotFoundError(f"找不到工程文件: {sb}")
    return StoryboardProject.model_validate_json(sb.read_text(encoding="utf-8"))


def save_project(project: StoryboardProject) -> Path:
    ensure_project_dirs(project.project_id)
    project.updated_at = utc_now_iso()
    sb = storyboard_path(project.project_id)
    tmp = sb.with_suffix(".json.tmp")
    tmp.write_text(project.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(sb)
    return sb


def create_project(
    title: str,
    project_id: str | None = None,
    mode: str = "original",
    aspect_ratio: str = "9:16",
    product_brief: str = "",
) -> StoryboardProject:
    pid = slugify_project_id(project_id or title)
    if storyboard_path(pid).exists():
        raise FileExistsError(f"项目已存在: {pid}")
    ensure_project_dirs(pid)
    project = StoryboardProject(
        project_id=pid,
        title=title,
        mode=mode,  # type: ignore[arg-type]
        aspect_ratio=aspect_ratio,  # type: ignore[arg-type]
        product_brief=product_brief,
    )
    save_project(project)
    return project


def probe_media(path: Path) -> dict[str, Any]:
    """调用 ffprobe 探测视频/音频文件的真实元数据。"""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 无法读取媒体文件 {path}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float(fmt.get("duration") or 0.0)
    if duration <= 0 and v_stream and v_stream.get("duration"):
        duration = float(v_stream["duration"])
    if duration <= 0 and a_stream and a_stream.get("duration"):
        duration = float(a_stream["duration"])

    fps = 0.0
    if v_stream:
        rate = v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "0/1"
        if "/" in rate:
            num, den = rate.split("/", 1)
            if float(den) > 0:
                fps = round(float(num) / float(den), 3)
        else:
            fps = float(rate)

    return {
        "duration_sec": round(duration, 3),
        "width": int(v_stream.get("width", 0)) if v_stream else 0,
        "height": int(v_stream.get("height", 0)) if v_stream else 0,
        "fps": fps,
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
    }


def resolve_project_file(project_id: str, rel_or_abs: str) -> Path | None:
    if not rel_or_abs:
        return None
    p = Path(rel_or_abs)
    if p.is_absolute():
        return p if p.exists() else None
    candidate = project_dir(project_id) / rel_or_abs
    if candidate.exists():
        return candidate
    # 兼容全局 assets/bgm 与 assets/sfx
    for base in (BGM_DIR, SFX_DIR):
        alt = base / rel_or_abs
        if alt.exists():
            return alt
    return None


def safe_filename(name: str, fallback_ext: str = "") -> str:
    stem = Path(name).stem
    ext = Path(name).suffix.lower() or fallback_ext
    safe_stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", stem).strip("_") or "file"
    return f"{safe_stem[:48]}{ext}"


def attach_candidate_clip(
    project_id: str,
    shot_id: str,
    source_path: Path,
    label: str = "",
) -> CandidateClip:
    """将视频片段归档到项目 clips/<shot_id>/ 并设为该镜头选中片段。"""
    project = load_project(project_id)
    shot = next((s for s in project.shots if s.shot_id == shot_id), None)
    if shot is None:
        raise ValueError(f"找不到分镜: {shot_id}")

    shot_clip_dir = project_dir(project_id) / "clips" / shot_id
    shot_clip_dir.mkdir(parents=True, exist_ok=True)
    clip_id = f"c_{uuid.uuid4().hex[:8]}"
    dest_name = f"{clip_id}_{safe_filename(source_path.name, '.mp4')}"
    dest_path = shot_clip_dir / dest_name
    shutil.copy2(source_path, dest_path)

    info = probe_media(dest_path)
    rel_path = dest_path.relative_to(project_dir(project_id)).as_posix()
    candidate = CandidateClip(
        clip_id=clip_id,
        file_path=rel_path,
        label=label or f"版本 {len(shot.candidates) + 1}",
        duration_sec=info["duration_sec"],
        width=info["width"],
        height=info["height"],
        fps=info["fps"],
        has_audio=info["has_audio"],
    )
    shot.candidates.append(candidate)
    shot.selected_clip_id = clip_id
    if shot.status in ("draft", "prompt_ready"):
        shot.status = "clip_uploaded"
    save_project(project)
    return candidate


def attach_shot_audio(project_id: str, shot_id: str, source_path: Path) -> tuple[str, float]:
    """将配音文件归档到项目 audio/ 并回填时长。"""
    project = load_project(project_id)
    shot = next((s for s in project.shots if s.shot_id == shot_id), None)
    if shot is None:
        raise ValueError(f"找不到分镜: {shot_id}")

    audio_dir = project_dir(project_id) / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    dest_name = f"{shot_id}_{uuid.uuid4().hex[:6]}_{safe_filename(source_path.name, '.wav')}"
    dest_path = audio_dir / dest_name
    shutil.copy2(source_path, dest_path)

    info = probe_media(dest_path)
    rel_path = dest_path.relative_to(project_dir(project_id)).as_posix()
    shot.audio_path = rel_path
    shot.audio_duration_sec = info["duration_sec"]
    if shot.audio_mode == "mute":
        shot.audio_mode = "tts_or_upload"
    save_project(project)
    return rel_path, info["duration_sec"]


def attach_shot_image(
    project_id: str,
    shot_id: str,
    source_path: Path,
    kind: str = "first_frame",
) -> str:
    """挂靠首帧图或 Blender 白模参考图。"""
    project = load_project(project_id)
    shot = next((s for s in project.shots if s.shot_id == shot_id), None)
    if shot is None:
        raise ValueError(f"找不到分镜: {shot_id}")

    subdir = "first_frames" if kind == "first_frame" else "blockouts"
    target_dir = project_dir(project_id) / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    dest_name = f"{shot_id}_{uuid.uuid4().hex[:6]}_{safe_filename(source_path.name, '.png')}"
    dest_path = target_dir / dest_name
    shutil.copy2(source_path, dest_path)
    rel_path = dest_path.relative_to(project_dir(project_id)).as_posix()
    if kind == "first_frame":
        shot.first_frame_image = rel_path
    else:
        shot.blender_blockout_image = rel_path
    save_project(project)
    return rel_path


def upsert_asset(
    project_id: str,
    name: str,
    asset_type: str,
    description: str = "",
    prompt_tags: str = "",
    source_image: Path | None = None,
    asset_id: str | None = None,
) -> AssetItem:
    project = load_project(project_id)
    aid = asset_id or f"asset_{uuid.uuid4().hex[:6]}"
    image_rel = ""
    if source_image is not None:
        target_dir = project_dir(project_id) / "assets"
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_path = target_dir / f"{aid}_{safe_filename(source_image.name, '.png')}"
        shutil.copy2(source_image, dest_path)
        image_rel = dest_path.relative_to(project_dir(project_id)).as_posix()

    existing = next((a for a in project.assets if a.id == aid), None)
    if existing:
        existing.name = name
        existing.asset_type = asset_type  # type: ignore[assignment]
        existing.description = description
        existing.prompt_tags = prompt_tags
        if image_rel:
            existing.image_path = image_rel
        item = existing
    else:
        item = AssetItem(
            id=aid,
            name=name,
            asset_type=asset_type,  # type: ignore[arg-type]
            description=description,
            prompt_tags=prompt_tags,
            image_path=image_rel,
        )
        project.assets.append(item)
    save_project(project)
    return item


def list_library_audio() -> dict[str, list[str]]:
    ensure_base_dirs()
    exts = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
    bgms = sorted(p.name for p in BGM_DIR.iterdir() if p.is_file() and p.suffix.lower() in exts)
    sfxs = sorted(p.name for p in SFX_DIR.iterdir() if p.is_file() and p.suffix.lower() in exts)
    return {"bgm": bgms, "sfx": sfxs}
