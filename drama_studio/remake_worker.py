"""局域网复刻工作台后台执行器：自动切镜对齐帧网格、串行调用副机 H3、FFmpeg 光学精修双母版合成。"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import traceback
from pathlib import Path
from typing import Any

from drama_studio import config
from drama_studio.analyzer import _build_contact_sheet, _detect_scenes, _extract_frame
from drama_studio.h3_client import MiniMaxH3Client
from drama_studio.models import ReferenceShot
from drama_studio.remake_store import (
    RemakePlan,
    RemakeShotPlan,
    SubtitleOverlayPlan,
    claim_next_job,
    ensure_remake_job_dirs,
    get_remake_job,
    load_remake_plan,
    recover_interrupted_jobs,
    remake_job_dir,
    update_remake_job,
)
from drama_studio.storage import probe_media

H3_GRID_FRAMES = (39, 56, 73, 90, 107, 124)
TIKTOK_OPTICAL_VF = (
    "scale=1080:1920:flags=lanczos:force_original_aspect_ratio=increase,"
    "crop=1080:1920,fps=30,setsar=1,"
    "unsharp=5:5:0.55:3:3:0.0,noise=alls=4:allf=t+u,eq=saturation=0.97:contrast=1.01"
)


def _choose_h3_grid_frames(duration_sec: float) -> int:
    """将镜头时长对齐到 H3 24fps 的 17k+5 黄金帧数网格（39~124 帧）。"""
    target_frames = max(39, round(duration_sec * 24.0))
    return min(H3_GRID_FRAMES, key=lambda g: abs(g - target_frames))


def _split_long_scenes(
    ranges: list[tuple[float, float]],
    max_chunk_sec: float = 5.4,
) -> list[tuple[float, float]]:
    """超过 5.4s 的单镜头自动均分，使每段都落在 H3 124 帧（5.17s）以内的最佳物理区间。"""
    out: list[tuple[float, float]] = []
    for start, end in ranges:
        dur = max(0.2, end - start)
        if dur <= max_chunk_sec:
            out.append((round(start, 3), round(end, 3)))
        else:
            parts = max(2, int((dur + max_chunk_sec - 0.01) // max_chunk_sec))
            step = dur / parts
            for i in range(parts):
                s = round(start + i * step, 3)
                e = round(end if i == parts - 1 else start + (i + 1) * step, 3)
                out.append((s, e))
    return out


def _cut_standardized_source_shot(
    ref_video: Path,
    start_sec: float,
    duration_sec: float,
    out_path: Path,
) -> None:
    """将参考镜头裁切并标准化为 736x1280 @ 24fps 的 rv2v 动作底片。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, start_sec):.3f}",
        "-t",
        f"{max(0.5, duration_sec):.3f}",
        "-i",
        str(ref_video),
        "-vf",
        "scale=736:1280:force_original_aspect_ratio=increase,crop=736:1280,fps=24,setsar=1",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "16",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"FFmpeg 切镜裁片失败 ({out_path.name}): {proc.stderr[-300:]}")


def _write_analysis_brief(
    root: Path,
    job: dict[str, Any],
    meta: dict[str, Any],
    shot_rows: list[dict[str, Any]],
    contact_sheet_rel: str,
) -> tuple[str, str]:
    """生成给本机 AI Agent 直接接单使用的 analysis_brief.md 与 plan_draft.json。"""
    prod_rel = job["product_image_rel"]
    prod_clean_candidates = list((root / "assets").glob("product_clean.*"))
    default_prod_ref = (
        f"assets/{prod_clean_candidates[0].name}" if prod_clean_candidates else prod_rel
    )
    mode_label = "去重二创版 (remix)" if job["mode"] == "remix" else "纯换品版 (swap)"

    lines = [
        f"# 局域网复刻任务拉片简报：{job['title']} (`{job['job_id']}`)",
        "",
        f"- **提单人**：{job['submitter']}",
        f"- **复刻模式**：{mode_label}",
        f"- **同事备注**：{job['note'] or '（无额外备注）'}",
        f"- **参考视频**：`{root / job['reference_video_rel']}` ({meta['width']}x{meta['height']} @ {meta['fps']:.1f}fps, {meta['duration_sec']:.2f}s)",
        f"- **上传产品图**：`{root / prod_rel}`",
        f"- **默认产品纯净图位置**：`{root / default_prod_ref}`（若原图带文字/杂乱背景，请先去字抠底覆盖到此路径）",
        f"- **全片总览拼图**：`{root / contact_sheet_rel}`",
        "",
        "## 已切分并对齐 H3 帧网格的镜头列表",
        "",
    ]
    for row in shot_rows:
        lines.append(
            f"- **{row['shot_id']}** | 原片 `{row['start_sec']:.2f}s ~ {row['end_sec']:.2f}s` ({row['orig_dur']:.2f}s) "
            f"-> 对齐 `{row['total_frames']} 帧` ({row['grid_dur']:.2f}s) | 底片 `{row['source_video']}` | 中帧 `{row['mid_frame']}`"
        )

    lines.extend(
        [
            "",
            "## 本机 AI 接单步骤（严格遵循 `.agents/skills/tiktok-rv2v-remake/SKILL.md`）",
            "",
            f"1. 读取 `{root / contact_sheet_rel}`（必要时查看各镜 `frames/S*_mid.jpg`）与产品图 `{root / prod_rel}`；",
            f"2. 若产品图带水印/文字，清洗后覆盖保存到 `{root / default_prod_ref}`；",
            f"3. 参考 `{root / 'plan_draft.json'}` 编写最终 `{root / 'plan.json'}`（每镜补全 6 段英文 `Ref2VA` 提示词；若为 `remix` 模式可填写 `character_t2i` 让副机自动先出浅灰底宠物/主角定妆照，并在各镜 `reference_images` 中加入 `assets/character_clean.png`）；",
            f"4. 执行提交命令触发副机队列与自动出片：",
            f"   ```bash",
            f"   uv run drama-studio remake-submit-plan {job['job_id']}",
            f"   ```",
        ]
    )

    brief_path = root / "analysis_brief.md"
    brief_path.write_text("\n".join(lines), encoding="utf-8")

    # 同时写入可直接编辑的 plan_draft.json 骨架
    draft_shots: list[RemakeShotPlan] = []
    for row in shot_rows:
        refs = [default_prod_ref]
        if job["mode"] == "remix":
            refs.append("assets/character_clean.png")
        draft_shots.append(
            RemakeShotPlan(
                shot_id=row["shot_id"],
                source_video=row["source_video"],
                total_frames=row["total_frames"],
                prompt="TODO: 填写 6 段英文 Ref2VA 提示词（subject_definitions / summary / retention_analysis / detailed_description / overall_soundscape / non_diegetic_music: N/A）",
                reference_images=refs,
                seed=0,
                steps=25,
                width=736,
                height=1280,
                enabled=True,
            )
        )

    draft = RemakePlan(
        job_id=job["job_id"],
        mode=job["mode"],
        character_t2i=None,
        shots=draft_shots,
        subtitle=SubtitleOverlayPlan(
            enabled=True,
            hook_text="",
            cta_text="",
            cta_duration_sec=2.0,
        ),
        notes=job["note"],
    )
    (root / "plan_draft.json").write_text(
        json.dumps(draft.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return "analysis_brief.md", "plan_draft.json"


def preprocess_remake_job(job_id: str) -> dict[str, Any]:
    """第 1 阶段（本机 CPU）：自动切镜、对齐 17k+5 帧网格裁片、生成拼图与拉片简报，进入待分析状态。"""
    job = get_remake_job(job_id)
    root = ensure_remake_job_dirs(job_id)
    ref_path = root / job["reference_video_rel"]
    if not ref_path.exists():
        raise FileNotFoundError(f"找不到上传的参考视频: {ref_path}")

    update_remake_job(job_id, status="preprocessing", progress_text="本机正在识别切点与抽帧...")
    meta = probe_media(ref_path)
    duration_sec = float(meta["duration_sec"] or 0.0)
    if duration_sec <= 0.1:
        raise RuntimeError("参考视频时长异常或无法读取，请检查上传文件是否为有效 MP4。")

    raw_scenes = _detect_scenes(ref_path, duration_sec)
    scenes = _split_long_scenes(raw_scenes, max_chunk_sec=5.4)

    ref_shots: list[ReferenceShot] = []
    shot_rows: list[dict[str, Any]] = []
    for idx, (start_sec, end_sec) in enumerate(scenes, start=1):
        shot_id = f"S{idx:02d}"
        orig_dur = max(0.3, end_sec - start_sec)
        grid_frames = _choose_h3_grid_frames(orig_dur)
        grid_dur = round(grid_frames / 24.0, 3)

        update_remake_job(
            job_id,
            progress_text=f"本机正在裁切对齐第 {idx}/{len(scenes)} 镜 ({shot_id})...",
        )
        src_rel = f"source_shots/{shot_id}.mp4"
        cut_dur = min(orig_dur, grid_dur) if orig_dur > grid_dur else orig_dur
        _cut_standardized_source_shot(ref_path, start_sec, cut_dur, root / src_rel)

        t_start = min(start_sec + 0.08, max(start_sec, end_sec - 0.05))
        t_mid = start_sec + orig_dur * 0.5
        t_end = max(start_sec, end_sec - 0.12)

        f_start = f"frames/{shot_id}_start.jpg"
        f_mid = f"frames/{shot_id}_mid.jpg"
        f_end = f"frames/{shot_id}_end.jpg"
        _extract_frame(ref_path, t_start, root / f_start)
        _extract_frame(ref_path, t_mid, root / f_mid)
        _extract_frame(ref_path, t_end, root / f_end)

        ref_shots.append(
            ReferenceShot(
                index=idx,
                start_sec=start_sec,
                end_sec=end_sec,
                duration_sec=round(orig_dur, 3),
                start_frame=f_start if (root / f_start).exists() else "",
                mid_frame=f_mid if (root / f_mid).exists() else "",
                end_frame=f_end if (root / f_end).exists() else "",
            )
        )
        shot_rows.append(
            {
                "shot_id": shot_id,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "orig_dur": orig_dur,
                "total_frames": grid_frames,
                "grid_dur": grid_dur,
                "source_video": src_rel,
                "mid_frame": f_mid,
            }
        )

    contact_rel = "contact_sheet.jpg"
    built_sheet = _build_contact_sheet(root, ref_shots, root / contact_rel)
    if not built_sheet:
        contact_rel = ""

    brief_rel, _ = _write_analysis_brief(root, job, meta, shot_rows, contact_rel)

    return update_remake_job(
        job_id,
        status="waiting_analysis",
        progress_text=f"切镜完成（共 {len(shot_rows)} 镜），等待本机 AI 分析写提示词...",
        error_text="",
        contact_sheet_rel=contact_rel,
        analysis_brief_rel=brief_rel,
        shots_total=len(shot_rows),
        shots_done=0,
    )


def _format_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}").replace("\n", r"\N")


def _write_tiktok_top_ass(
    out_path: Path,
    total_duration: float,
    hook_text: str,
    cta_text: str,
    cta_duration_sec: float = 2.0,
) -> Path:
    """生成欧美 TikTok 顶部安全区白字粗黑描边 ASS 字幕（MarginV=310, 64px, Outline=6）。"""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: TikTokTop,Arial Rounded MT Bold,64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,"
        "-1,0,0,0,100,100,0,0,1,6,0,8,70,70,310,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events: list[str] = []
    hook = (hook_text or "").strip()
    cta = (cta_text or "").strip()
    cta_dur = max(0.8, min(cta_duration_sec, max(0.8, total_duration * 0.45)))

    if hook and cta:
        split_t = max(0.8, total_duration - cta_dur)
        events.append(
            f"Dialogue: 0,{_format_ass_time(0.0)},{_format_ass_time(split_t)},TikTokTop,,0,0,0,,{_escape_ass_text(hook)}"
        )
        events.append(
            f"Dialogue: 0,{_format_ass_time(split_t)},{_format_ass_time(total_duration)},TikTokTop,,0,0,0,,{_escape_ass_text(cta)}"
        )
    elif hook:
        events.append(
            f"Dialogue: 0,{_format_ass_time(0.0)},{_format_ass_time(total_duration)},TikTokTop,,0,0,0,,{_escape_ass_text(hook)}"
        )
    elif cta:
        events.append(
            f"Dialogue: 0,{_format_ass_time(0.0)},{_format_ass_time(total_duration)},TikTokTop,,0,0,0,,{_escape_ass_text(cta)}"
        )

    out_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_path


def _resolve_bgm_path(bgm_setting: str) -> Path | None:
    if bgm_setting:
        p = Path(bgm_setting)
        if p.is_absolute() and p.exists():
            return p
        cand = config.BGM_DIR / bgm_setting
        if cand.exists():
            return cand
        cand2 = config.ROOT_DIR / bgm_setting
        if cand2.exists():
            return cand2
    default_bgm = config.BGM_DIR / "builtin_upbeat_loop.wav"
    if default_bgm.exists():
        return default_bgm
    if config.BGM_DIR.exists():
        for f in sorted(config.BGM_DIR.iterdir()):
            if f.is_file() and f.suffix.lower() in (".wav", ".mp3", ".m4a", ".aac"):
                return f
    return None


def _escape_ffmpeg_filter_path(path: Path) -> str:
    s = str(path.resolve())
    return s.replace("\\", r"\\").replace(":", r"\:").replace("'", r"\'")


def composite_remake_masters(job_id: str, plan: RemakePlan) -> tuple[str, str]:
    """第 4 阶段：FFmpeg iPhone 光学精修 + 原生拟音/BGM 混音，导出无字幕母版与贴字终稿。"""
    root = remake_job_dir(job_id)
    out_dir = root / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    enabled_shots = [s for s in plan.shots if s.enabled]
    clip_paths: list[Path] = []
    for shot in enabled_shots:
        p = root / "generated_shots" / f"{shot.shot_id}.mp4"
        if not p.exists():
            raise FileNotFoundError(f"缺少已生成的镜头文件: {p}")
        clip_paths.append(p)

    # 先拼接每个镜头（同时兜底个别无音轨片段，补静音轨确保 concat 永不报错）
    cmd: list[str] = ["ffmpeg", "-y", "-v", "error"]
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    total_est_dur = 0.0

    for idx, clip in enumerate(clip_paths):
        info = probe_media(clip)
        dur = max(0.3, float(info["duration_sec"] or 2.0))
        total_est_dur += dur
        cmd.extend(["-i", str(clip)])
        filter_parts.append(f"[{idx}:v]{TIKTOK_OPTICAL_VF}[v{idx}]")
        if info["has_audio"]:
            filter_parts.append(
                f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{idx}]"
            )
        else:
            filter_parts.append(
                f"anullsrc=r=44100:cl=stereo,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[a{idx}]"
            )
        concat_inputs.append(f"[v{idx}][a{idx}]")

    n = len(clip_paths)
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[vout][anative]")

    bgm_path = _resolve_bgm_path(plan.subtitle.bgm_path)
    native_vol = max(0.0, float(plan.subtitle.native_audio_volume))
    bgm_vol = max(0.0, float(plan.subtitle.bgm_volume))

    if bgm_path is not None and bgm_vol > 0.0:
        bgm_idx = n
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        fade_start = max(0.0, total_est_dur - 0.8)
        filter_parts.append(
            f"[anative]volume={native_vol:.2f}[a_main];"
            f"[{bgm_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"atrim=0:{total_est_dur:.3f},afade=t=out:st={fade_start:.3f}:d=0.8,"
            f"volume={bgm_vol:.2f}[a_bgm];"
            f"[a_main][a_bgm]amix=inputs=2:duration=first:dropout_transition=0,alimiter=limit=0.95[aout]"
        )
    else:
        filter_parts.append(f"[anative]volume={native_vol:.2f},alimiter=limit=0.95[aout]")

    clean_path = out_dir / "master_clean.mp4"
    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(clean_path),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not clean_path.exists():
        raise RuntimeError(f"FFmpeg 光学精修合成纯净母版失败: {proc.stderr[-400:]}")

    clean_rel = "output/master_clean.mp4"
    subtitled_rel = ""

    sub = plan.subtitle
    if sub.enabled and ((sub.hook_text or "").strip() or (sub.cta_text or "").strip()):
        clean_info = probe_media(clean_path)
        actual_dur = float(clean_info["duration_sec"] or total_est_dur)
        ass_path = _write_tiktok_top_ass(
            out_path=out_dir / "tiktok_top.ass",
            total_duration=actual_dur,
            hook_text=sub.hook_text,
            cta_text=sub.cta_text,
            cta_duration_sec=sub.cta_duration_sec,
        )
        sub_path = out_dir / "master_subtitled.mp4"
        sub_cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(clean_path),
            "-vf",
            f"ass='{_escape_ffmpeg_filter_path(ass_path)}'",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-c:a",
            "copy",
            str(sub_path),
        ]
        sub_proc = subprocess.run(sub_cmd, capture_output=True, text=True, check=False)
        if sub_proc.returncode != 0 or not sub_path.exists():
            raise RuntimeError(f"FFmpeg 烧录 TikTok 顶部字幕失败: {sub_proc.stderr[-400:]}")
        subtitled_rel = "output/master_subtitled.mp4"

    return clean_rel, subtitled_rel


def run_remake_render_job(
    job_id: str,
    h3_client: MiniMaxH3Client | None = None,
) -> dict[str, Any]:
    """第 3~4 阶段：串行调副机 H3 完成 t2i + 逐镜 rv2v（支持断点跳过）并自动 FFmpeg 合成双母版。"""
    root = remake_job_dir(job_id)
    plan = load_remake_plan(job_id)
    h3 = h3_client or MiniMaxH3Client()
    if not h3.is_configured():
        raise RuntimeError("尚未配置副机 H3_API_KEY，请在 .env 中填入密钥后重试。")

    enabled_shots = [s for s in plan.shots if s.enabled]
    total = len(enabled_shots)
    update_remake_job(
        job_id,
        status="generating",
        shots_total=total,
        progress_text=f"正在准备副机生成任务（共 {total} 镜）...",
    )

    # 1. 可选：去重模式先生成统一主角/宠物定妆照（原子落盘，非空即跳过实现断点续跑）
    if plan.character_t2i is not None:
        char_out = (root / plan.character_t2i.output_path).resolve()
        if root.resolve() not in char_out.parents:
            raise ValueError(f"非法 character_t2i 输出路径: {plan.character_t2i.output_path}")
        if not (char_out.exists() and char_out.stat().st_size > 0):
            update_remake_job(job_id, progress_text="副机生成去重主角定妆照 (t2i)...")
            h3.generate_t2i(
                prompt=plan.character_t2i.prompt,
                output_path=char_out,
                width=plan.character_t2i.width,
                height=plan.character_t2i.height,
                steps=plan.character_t2i.steps,
                cfg=plan.character_t2i.cfg,
                seed=plan.character_t2i.seed,
                on_progress=lambda msg: update_remake_job(job_id, progress_text=msg),
            )

    # 2. 逐镜 rv2v 生成（严格 25 步 HD，已生成镜头自动断点跳过）
    for idx, shot in enumerate(enabled_shots, start=1):
        out_mp4 = root / "generated_shots" / f"{shot.shot_id}.mp4"
        if out_mp4.exists() and out_mp4.stat().st_size > 1024:
            update_remake_job(
                job_id,
                shots_done=idx,
                progress_text=f"已断点复用第 {idx}/{total} 镜 ({shot.shot_id})...",
            )
            continue

        src_mp4 = (root / shot.source_video).resolve()
        ref_imgs = [(root / rel).resolve() for rel in shot.reference_images]
        for rp in ref_imgs:
            if not rp.exists():
                raise FileNotFoundError(f"镜头 {shot.shot_id} 缺少参考图: {rp}")

        prefix = f"副机生成中 ({idx}/{total} 镜 · {shot.shot_id})"
        update_remake_job(job_id, progress_text=f"{prefix}：提交中...")
        h3.generate_rv2v(
            source_video=src_mp4,
            reference_images=ref_imgs,
            prompt=shot.prompt,
            output_path=out_mp4,
            width=shot.width,
            height=shot.height,
            total_frames=shot.total_frames,
            steps=shot.steps,
            seed=shot.seed,
            on_progress=lambda msg, p=prefix: update_remake_job(job_id, progress_text=f"{p} · {msg}"),
        )
        update_remake_job(job_id, shots_done=idx, progress_text=f"已完成第 {idx}/{total} 镜 ({shot.shot_id})")

    # 3. FFmpeg 光学精修与双母版压制
    update_remake_job(job_id, status="compositing", progress_text="FFmpeg 正在执行 iPhone 光学精修与双母版合成...")
    clean_rel, subtitled_rel = composite_remake_masters(job_id, plan)

    return update_remake_job(
        job_id,
        status="done",
        shots_done=total,
        output_clean_rel=clean_rel,
        output_subtitled_rel=subtitled_rel,
        progress_text=f"全部完成（共 {total} 镜），可直接在线预览与下载成片！",
        error_text="",
    )


class RemakeWorkerManager:
    """单线程串行后台调度器：优先执行本机快速切镜，再严格串行调度副机 GPU 渲染。"""

    def __init__(self, poll_interval_sec: float = 1.5) -> None:
        self.poll_interval_sec = poll_interval_sec
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        recover_interrupted_jobs()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="remake-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def trigger(self) -> None:
        """立刻唤醒 Worker 检查新任务。"""
        self._wake_event.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            did_work = False

            # 1. 优先处理所有刚上传的快速切镜任务（CPU，耗时仅数秒）
            pre_job = claim_next_job("queued_preprocess", "preprocessing", "本机正在切镜与抽帧...")
            if pre_job is not None:
                did_work = True
                jid = pre_job["job_id"]
                try:
                    preprocess_remake_job(jid)
                except Exception as exc:
                    update_remake_job(
                        jid,
                        status="failed",
                        progress_text="切镜预处理失败",
                        error_text=f"{exc}\n{traceback.format_exc()[-400:]}",
                    )
                continue

            # 2. 串行认领 1 条已写好 plan.json 的任务推给副机渲染
            ren_job = claim_next_job("queued_render", "generating", "准备连接副机 MiniMax H3...")
            if ren_job is not None:
                did_work = True
                jid = ren_job["job_id"]
                try:
                    run_remake_render_job(jid)
                except Exception as exc:
                    update_remake_job(
                        jid,
                        status="failed",
                        progress_text="副机生成或合成失败（可点重试断点续跑）",
                        error_text=str(exc),
                    )
                continue

            if not did_work:
                self._wake_event.wait(timeout=self.poll_interval_sec)
                self._wake_event.clear()


worker_manager = RemakeWorkerManager()
