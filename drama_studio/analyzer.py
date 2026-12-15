"""爆款参考视频拉片预处理：物理切镜、关键帧抽取、总览接触表与本地 Whisper 转写。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from drama_studio.config import WHISPER_COMPUTE_TYPE, WHISPER_DEVICE, WHISPER_MODEL
from drama_studio.models import ReferenceAnalysis, ReferenceShot, Shot
from drama_studio.storage import (
    ensure_project_dirs,
    load_project,
    probe_media,
    project_dir,
    safe_filename,
    save_project,
)


def _detect_scenes(video_path: Path, duration_sec: float) -> list[tuple[float, float]]:
    """使用 PySceneDetect 检测镜头切点，输出 (start_sec, end_sec) 列表。"""
    from scenedetect import AdaptiveDetector, ContentDetector, open_video
    from scenedetect.scene_manager import SceneManager

    video = open_video(str(video_path))
    scene_manager = SceneManager()
    scene_manager.add_detector(AdaptiveDetector(adaptive_threshold=2.8, min_scene_len=12))
    scene_manager.detect_scenes(video, show_progress=False)
    scene_list = scene_manager.get_scene_list()

    if not scene_list:
        video2 = open_video(str(video_path))
        sm2 = SceneManager()
        sm2.add_detector(ContentDetector(threshold=26.0, min_scene_len=12))
        sm2.detect_scenes(video2, show_progress=False)
        scene_list = sm2.get_scene_list()

    if not scene_list:
        return [(0.0, max(duration_sec, 0.1))]

    raw_ranges: list[tuple[float, float]] = [
        (round(float(s.seconds), 3), round(float(e.seconds), 3)) for s, e in scene_list
    ]
    # 合并极短碎镜（<0.45 秒）
    merged: list[tuple[float, float]] = []
    for start, end in raw_ranges:
        if end - start < 0.45 and merged:
            prev_s, _ = merged[-1]
            merged[-1] = (prev_s, end)
        else:
            merged.append((start, end))
    return merged or [(0.0, max(duration_sec, 0.1))]


def _extract_frame(video_path: Path, timestamp_sec: float, out_path: Path) -> bool:
    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{max(0.0, timestamp_sec):.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-q:v",
        "3",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode == 0 and out_path.exists()


def _transcribe_audio(video_path: Path, work_dir: Path, has_audio: bool) -> tuple[str, list[dict[str, Any]]]:
    """用 faster-whisper 本地转写带时间戳的台词稿。"""
    if not has_audio:
        return "", []

    wav_path = work_dir / "reference_audio_16k.wav"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(wav_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not wav_path.exists():
        return "", []

    from faster_whisper import WhisperModel
    import wave
    import numpy as np

    # 直接读取 16kHz PCM 为 float32 numpy 数组，彻底绕开 PyAV 19+ 移除 metadata_errors 的兼容问题
    with wave.open(str(wav_path), "rb") as wf:
        pcm_bytes = wf.readframes(wf.getnframes())
    audio_np = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0

    model = WhisperModel(
        WHISPER_MODEL,
        device=WHISPER_DEVICE,
        compute_type=WHISPER_COMPUTE_TYPE,
    )
    segments_iter, _ = model.transcribe(
        audio_np,
        language="zh",
        vad_filter=True,
        beam_size=3,
    )
    segments: list[dict[str, Any]] = []
    texts: list[str] = []
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": text,
            }
        )
        texts.append(text)
    return " ".join(texts), segments


def _build_contact_sheet(
    root: Path,
    ref_shots: list[ReferenceShot],
    out_path: Path,
) -> str:
    """生成带镜头编号与时间码的拉片总览拼图，便于多模态模型一次纵览全片。"""
    thumbs: list[tuple[ReferenceShot, Image.Image]] = []
    thumb_w, thumb_h = 270, 480
    for shot in ref_shots:
        rel = shot.mid_frame or shot.start_frame
        if not rel:
            continue
        img_path = root / rel
        if not img_path.exists():
            continue
        with Image.open(img_path) as im:
            im_rgb = im.convert("RGB")
            ratio = im_rgb.width / max(im_rgb.height, 1)
            if ratio > 1.0:
                thumb_w, thumb_h = 420, 236
            im_rgb.thumbnail((thumb_w, thumb_h))
            canvas = Image.new("RGB", (thumb_w, thumb_h), (18, 20, 26))
            ox = (thumb_w - im_rgb.width) // 2
            oy = (thumb_h - im_rgb.height) // 2
            canvas.paste(im_rgb, (ox, oy))
            thumbs.append((shot, canvas))

    if not thumbs:
        return ""

    cols = min(5, len(thumbs))
    rows = (len(thumbs) + cols - 1) // cols
    pad = 12
    header_h = 34
    sheet_w = cols * (thumb_w + pad) + pad
    sheet_h = rows * (thumb_h + header_h + pad) + pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), (12, 14, 18))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    for idx, (shot, img) in enumerate(thumbs):
        r, c = divmod(idx, cols)
        x = pad + c * (thumb_w + pad)
        y = pad + r * (thumb_h + header_h + pad)
        draw.rectangle([x, y, x + thumb_w, y + header_h], fill=(28, 33, 44))
        label = f"#{shot.index:02d}  {shot.start_sec:.1f}s-{shot.end_sec:.1f}s ({shot.duration_sec:.1f}s)"
        draw.text((x + 8, y + 10), label, fill=(245, 210, 90), font=font)
        sheet.paste(img, (x, y + header_h))

    sheet.save(out_path, quality=88)
    return out_path.relative_to(root).as_posix()


def _write_analysis_brief(root: Path, ref: ReferenceAnalysis) -> Path:
    """生成给 AI 大脑阅读的拉片摘要 Markdown。"""
    lines = [
        "# 参考视频拉片预处理摘要",
        "",
        f"- 源文件：`{ref.source_video}`",
        f"- 来源链接：{ref.source_url or '（本地文件）'}",
        f"- 规格：{ref.width}x{ref.height} @ {ref.fps}fps，总时长 {ref.duration_sec:.2f}s",
        f"- 检测镜头数：{len(ref.shots)}",
        f"- 视觉总览图：`{ref.contact_sheet}`",
        "",
        "## 完整转写文案",
        ref.full_transcript or "（无语音或跳过转写）",
        "",
        "## 逐镜头时间轴与关键帧",
        "",
        "| 镜号 | 时间段 | 时长 | 中间帧 | 对应台词 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for s in ref.shots:
        text = (s.transcript or "").replace("|", "｜")
        lines.append(
            f"| #{s.index:02d} | {s.start_sec:.2f}s - {s.end_sec:.2f}s | {s.duration_sec:.2f}s | `{s.mid_frame}` | {text} |"
        )
    out = root / "reference" / "analysis_brief.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def ingest_reference_video(
    project_id: str,
    video_path: Path,
    source_url: str = "",
    skip_asr: bool = False,
    seed_shots: bool = True,
) -> ReferenceAnalysis:
    """导入参考视频并完成切镜、抽帧、接触表、语音转写与可选初始分镜生成。"""
    root = ensure_project_dirs(project_id)
    project = load_project(project_id)

    ref_dir = root / "reference"
    frames_dir = ref_dir / "frames"
    # 清理旧抽帧
    for old in frames_dir.glob("*.jpg"):
        old.unlink(missing_ok=True)

    dest_video = ref_dir / safe_filename(video_path.name, ".mp4")
    if video_path.resolve() != dest_video.resolve():
        shutil.copy2(video_path, dest_video)

    meta = probe_media(dest_video)
    ranges = _detect_scenes(dest_video, meta["duration_sec"])

    full_transcript = ""
    segments: list[dict[str, Any]] = []
    if not skip_asr and meta["has_audio"]:
        try:
            full_transcript, segments = _transcribe_audio(dest_video, ref_dir, True)
        except Exception as exc:
            full_transcript = f"[语音转写失败，可重试或跳过: {exc}]"

    ref_shots: list[ReferenceShot] = []
    for idx, (start_s, end_s) in enumerate(ranges, start=1):
        dur = round(max(0.1, end_s - start_s), 3)
        t_start = start_s + dur * 0.12
        t_mid = start_s + dur * 0.50
        t_end = start_s + dur * 0.88

        f_start = frames_dir / f"shot_{idx:02d}_start.jpg"
        f_mid = frames_dir / f"shot_{idx:02d}_mid.jpg"
        f_end = frames_dir / f"shot_{idx:02d}_end.jpg"

        rel_start = f_start.relative_to(root).as_posix() if _extract_frame(dest_video, t_start, f_start) else ""
        rel_mid = f_mid.relative_to(root).as_posix() if _extract_frame(dest_video, t_mid, f_mid) else ""
        rel_end = f_end.relative_to(root).as_posix() if _extract_frame(dest_video, t_end, f_end) else ""

        # 将时间重叠的转写段落绑定到当前镜头
        matched_text: list[str] = []
        for seg in segments:
            overlap = min(end_s, seg["end"]) - max(start_s, seg["start"])
            seg_mid = (seg["start"] + seg["end"]) / 2.0
            if overlap > 0.15 or (start_s <= seg_mid <= end_s):
                matched_text.append(seg["text"])

        ref_shots.append(
            ReferenceShot(
                index=idx,
                start_sec=start_s,
                end_sec=end_s,
                duration_sec=dur,
                transcript=" ".join(matched_text),
                start_frame=rel_start,
                mid_frame=rel_mid,
                end_frame=rel_end,
            )
        )

    contact_rel = _build_contact_sheet(root, ref_shots, ref_dir / "contact_sheet.jpg")

    analysis = ReferenceAnalysis(
        source_video=dest_video.relative_to(root).as_posix(),
        source_url=source_url,
        duration_sec=meta["duration_sec"],
        width=meta["width"],
        height=meta["height"],
        fps=meta["fps"],
        full_transcript=full_transcript,
        contact_sheet=contact_rel,
        shots=ref_shots,
    )

    project.mode = "reference_remake"
    project.reference = analysis

    # 如果当前工程尚无分镜，自动初始化与参考片一一对应的分镜草稿（等待 AI 大脑填充运镜与二创提示词）
    if seed_shots and not project.shots:
        seeded: list[Shot] = []
        for rs in ref_shots:
            beat = "hook" if rs.index == 1 else ("cta" if rs.index == len(ref_shots) else "setup")
            seeded.append(
                Shot(
                    shot_id=f"S{rs.index:02d}",
                    order=rs.index,
                    beat=beat,  # type: ignore[arg-type]
                    duration_sec=max(1.5, round(rs.duration_sec, 2)),
                    dialogue=rs.transcript,
                    reference_shot_index=rs.index,
                    reference_frame_path=rs.mid_frame or rs.start_frame,
                    visual_description="待 AI 拉片分析与二创改写",
                    status="draft",
                )
            )
        project.shots = seeded

    save_project(project)
    _write_analysis_brief(root, analysis)
    return analysis
