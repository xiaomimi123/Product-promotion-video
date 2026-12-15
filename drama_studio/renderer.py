"""核心 FFmpeg 全自动成片剪辑引擎。

支持：
- 多来源不同分辨率/帧率片段归一化（默认 9:16 1080x1920@30fps，支持 16:9）
- 静态实拍/产品图与首帧占位图自动微推镜动态化（Ken Burns）
- 配音驱动镜头时长（裁剪废帧 + 自然范围自动变速对齐 + 防鬼畜裁切/尾帧延长）
- 混合音轨（外部配音/TTS、保留视频原声、混合、静音）
- 分镜级转场（硬切 / 闪白 / 叠化）与精准时间轴计算
- 网感爆款 ASS 字幕（安全区粗黑描边 + 【关键词】与 highlight_words 高亮变色 + 自动短句断行 + 顶部悬念大标题条）
- BGM 循环与人声 Sidechain 自动闪避 + 反转/玩梗节点 SFX 自动打点混音
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from drama_studio.config import ASPECT_DIMENSIONS, BGM_DIR, DEFAULT_CHINESE_FONT, SFX_DIR
from drama_studio.models import Shot, StoryboardProject, utc_now_iso
from drama_studio.sfx_gen import BEAT_DEFAULT_SFX, ensure_builtin_audio_library
from drama_studio.storage import (
    load_project,
    probe_media,
    project_dir,
    resolve_project_file,
    save_project,
)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


@dataclass
class PreparedSegment:
    shot: Shot
    video_path: Path
    duration_sec: float
    timeline_start: float = 0.0
    timeline_end: float = 0.0


def _run_ffmpeg(cmd: list[str], cwd: Path | None = None) -> None:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").splitlines()[-25:])
        raise RuntimeError(f"FFmpeg 执行失败:\n命令: {' '.join(cmd)}\n错误输出:\n{tail}")


def _atempo_chain(speed: float) -> str:
    """将任意倍速拆解为合法的 FFmpeg atempo 滤镜链（每级 [0.5, 2.0]）。"""
    factors: list[float] = []
    cur = speed
    while cur > 2.0:
        factors.append(2.0)
        cur /= 2.0
    while cur < 0.5:
        factors.append(0.5)
        cur /= 0.5
    factors.append(cur)
    return ",".join(f"atempo={f:.5f}" for f in factors)


def _format_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        cs = 0
        s += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")


def _split_outside_brackets(text: str, sep_chars: str) -> list[str]:
    """仅在【】高亮标记外部按指定标点切分，避免把【夫君~！】这类词劈断。"""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "【":
            depth += 1
            buf.append(ch)
        elif ch == "】":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif depth == 0 and ch in sep_chars:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_subtitle_chunks(raw_text: str, max_chars: int = 13) -> list[str]:
    """按标点与字数把口播台词切成清爽单行短句，保留【】高亮标记完整。"""
    text = re.sub(r"\s+", " ", (raw_text or "").strip())
    if not text:
        return []
    # 先按中文主要停顿标点分段（不切断【】内部）
    parts = _split_outside_brackets(text, "。！？!?；;\n")
    chunks: list[str] = []
    for part in parts:
        subparts = _split_outside_brackets(part, "，,、")
        buf = ""
        for sp in subparts:
            visible_buf = re.sub(r"[【】]", "", buf)
            visible_sp = re.sub(r"[【】]", "", sp)
            if not buf:
                buf = sp
            elif len(visible_buf) + len(visible_sp) + 1 <= max_chars:
                buf = f"{buf} {sp}"
            else:
                chunks.append(buf)
                buf = sp
        if buf:
            chunks.append(buf)

    # 兜底切分超长无标点段落
    final_chunks: list[str] = []
    for c in chunks:
        vis = re.sub(r"[【】]", "", c).strip()
        if not vis:
            continue
        if len(vis) <= max_chars + 4:
            final_chunks.append(c)
        else:
            # 简单均分两段（尽量不切断【】内部）
            mid = len(c) // 2
            open_pos = c.rfind("【", 0, mid)
            close_pos = c.find("】", open_pos) if open_pos != -1 else -1
            if open_pos != -1 and close_pos != -1 and open_pos < mid <= close_pos:
                mid = close_pos + 1
            left = c[:mid].strip()
            right = c[mid:].strip()
            if re.sub(r"[【】]", "", left).strip():
                final_chunks.append(left)
            if re.sub(r"[【】]", "", right).strip():
                final_chunks.append(right)
    return final_chunks


def _apply_ass_highlights(chunk: str, highlight_words: list[str], beat: str) -> str:
    """把【关键词】和 highlight_words 转为高能亮黄/亮红大字 ASS 标签。"""
    # 反转/钩子用高能金黄，软植入/CTA 用醒目暖金
    color_tag = r"\c&H00D8FF&\fscx112\fscy112" if beat not in ("twist",) else r"\c&H3B4AFF&\fscx115\fscy115"
    reset_tag = r"\c&HFFFFFF&\fscx100\fscy100"

    escaped = _escape_ass_text(chunk)
    # 1. 处理【关键词】
    def _repl_bracket(m: re.Match[str]) -> str:
        inner = m.group(1)
        return "{" + color_tag + "}" + inner + "{" + reset_tag + "}"

    styled = re.sub(r"【([^】]+)】", _repl_bracket, escaped)
    # 兜底清理任何不成对的残留标记括号
    styled = styled.replace("【", "").replace("】", "")

    # 2. 处理额外的 highlight_words
    for word in highlight_words:
        w = word.strip()
        if not w:
            continue
        ew = _escape_ass_text(w)
        if ew in styled and ("{" + color_tag + "}" + ew) not in styled:
            styled = styled.replace(ew, "{" + color_tag + "}" + ew + "{" + reset_tag + "}")
    return styled


def build_ass_subtitles(
    project: StoryboardProject,
    segments: list[PreparedSegment],
    width: int,
    height: int,
    out_ass_path: Path,
) -> Path:
    """生成带网感安全区高亮字幕与顶部悬念标题条的 ASS 字幕文件。"""
    rs = project.render_settings
    font_name = rs.subtitle_font or DEFAULT_CHINESE_FONT
    font_size = rs.subtitle_font_size or (62 if height > width else 52)
    is_vertical = height >= width

    # 竖屏避开抖音底部文案栏 (MarginV=340) 和右侧点赞栏 (MarginR=125)
    margin_l = 70 if is_vertical else 90
    margin_r = 125 if is_vertical else 90
    margin_v = 340 if is_vertical else 75

    banner_size = 54 if is_vertical else 46
    banner_margin_v = 195 if is_vertical else 45

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Dialogue,{font_name},{font_size},&H00FFFFFF,&H0000FFFF,&H00121212,&H80000000,-1,0,0,0,100,100,1,0,1,5,2,2,{margin_l},{margin_r},{margin_v},1
Style: TopBanner,{font_name},{banner_size},&H0026E0FF,&H00FFFFFF,&H000D0D0D,&HB4101014,-1,0,0,0,100,100,2,0,3,14,0,8,65,65,{banner_margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []

    total_end = segments[-1].timeline_end if segments else 0.0
    if rs.top_banner_enabled and rs.top_banner_text.strip() and total_end > 0:
        banner_txt = _escape_ass_text(rs.top_banner_text.strip())
        events.append(
            f"Dialogue: 2,0:00:00.00,{_format_ass_time(total_end)},TopBanner,,0,0,0,,{banner_txt}"
        )

    if rs.subtitle_enabled:
        for seg in segments:
            raw_sub = (seg.shot.subtitle_override or seg.shot.dialogue or "").strip()
            if not raw_sub:
                continue
            chunks = _split_subtitle_chunks(raw_sub, max_chars=13 if is_vertical else 20)
            if not chunks:
                continue
            weights = [max(1, len(re.sub(r"[【】]", "", c))) for c in chunks]
            total_w = sum(weights)
            # 支持原生音画镜头前段空镜/走位延迟出字幕，并留一点收尾呼吸间隙防止和下镜粘连
            seg_len = max(0.25, seg.timeline_end - seg.timeline_start)
            sub_offset = max(0.0, min(float(getattr(seg.shot, "subtitle_start_offset_sec", 0.0) or 0.0), max(0.0, seg_len - 0.35)))
            usable_span = max(0.25, (seg_len - sub_offset) - 0.06)
            cursor = seg.timeline_start + sub_offset + 0.03
            for chunk, w in zip(chunks, weights):
                chunk_dur = usable_span * (w / total_w)
                st = _format_ass_time(cursor)
                ed = _format_ass_time(min(seg.timeline_end, cursor + chunk_dur))
                styled = _apply_ass_highlights(chunk, seg.shot.highlight_words, seg.shot.beat)
                events.append(f"Dialogue: 1,{st},{ed},Dialogue,,0,0,0,,{styled}")
                cursor += chunk_dur

    out_ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_ass_path


def _prepare_shot_segment(
    project: StoryboardProject,
    shot: Shot,
    idx: int,
    width: int,
    height: int,
    fps: int,
    tmp_dir: Path,
    allow_placeholder: bool,
) -> PreparedSegment:
    """将单个分镜归一化为标准分辨率/帧率/音轨长度的中间 MP4。"""
    candidate = shot.selected_candidate()
    media_path: Path | None = None
    is_image = False

    if candidate is not None:
        media_path = resolve_project_file(project.project_id, candidate.file_path)
        if media_path and media_path.suffix.lower() in IMAGE_EXTS:
            is_image = True

    if media_path is None and allow_placeholder and shot.first_frame_image:
        media_path = resolve_project_file(project.project_id, shot.first_frame_image)
        if media_path is not None:
            is_image = True

    if media_path is None:
        raise FileNotFoundError(
            f"分镜 {shot.shot_id} 尚未上传视频片段（也没有可用的首帧占位图）。"
            "请先在 Web 审查台拖入视频片段，或勾选“允许未传片段用首帧图预览”。"
        )

    audio_path: Path | None = None
    audio_dur = 0.0
    if shot.audio_mode in ("tts_or_upload", "mix") and shot.audio_path:
        audio_path = resolve_project_file(project.project_id, shot.audio_path)
        if audio_path is not None:
            audio_dur = probe_media(audio_path)["duration_sec"]

    media_meta = probe_media(media_path) if not is_image else {"duration_sec": 0.0, "has_audio": False}
    raw_video_dur = float(media_meta["duration_sec"])
    trim_s = max(0.0, shot.trim_start_sec)
    trim_e = max(0.0, shot.trim_end_sec)
    usable_video_dur = max(0.2, raw_video_dur - trim_s - trim_e) if not is_image else max(1.0, shot.duration_sec)

    # 决定本镜目标时长：有配音时严格以配音驱动镜头时长
    if audio_dur > 0:
        target_dur = round(audio_dur + 0.14, 3)
    elif not is_image and shot.audio_mode == "keep_video_audio":
        target_dur = round(usable_video_dur, 3)
    else:
        target_dur = round(max(0.8, shot.duration_sec if shot.duration_sec > 0 else usable_video_dur), 3)

    seg_out = tmp_dir / f"seg_{idx:03d}.mp4"
    cmd: list[str] = ["ffmpeg", "-y"]
    filter_parts: list[str] = []

    if is_image:
        # 静态图片（实拍产品图 / 首帧占位）加平滑轻微缓慢推镜（Ken Burns）
        total_frames = max(1, int(round(target_dur * fps)))
        cmd.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{target_dur:.3f}", "-i", str(media_path)])
        filter_parts.append(
            f"[0:v]scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,"
            f"crop={width * 2}:{height * 2},"
            f"zoompan=z='min(zoom+0.0008,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={width}x{height}:fps={fps},"
            f"trim=duration={target_dur:.3f},setpts=PTS-STARTPTS,format=yuv420p[vout]"
        )
        video_speed = 1.0
    else:
        cmd.extend(["-ss", f"{trim_s:.3f}", "-t", f"{usable_video_dur:.3f}", "-i", str(media_path)])
        ratio = target_dur / usable_video_dur
        v_chain = [
            f"scale={width}:{height}:force_original_aspect_ratio=increase",
            f"crop={width}:{height}",
            f"fps={fps}",
        ]
        video_speed = 1.0
        if shot.speed_mode == "auto_fit" and 0.65 <= ratio <= 1.55 and abs(ratio - 1.0) > 0.03:
            # ratio = target / usable => PTS 乘 ratio，音频倍速 = 1 / ratio
            v_chain.append(f"setpts={ratio:.6f}*PTS")
            video_speed = 1.0 / ratio
        elif ratio > 1.02:
            # 片段比配音短较多：温和减速到最多 1.32x + 尾帧平滑定格补齐
            slow_ratio = min(1.32, ratio) if shot.speed_mode == "auto_fit" else 1.0
            if slow_ratio > 1.02:
                v_chain.append(f"setpts={slow_ratio:.6f}*PTS")
                video_speed = 1.0 / slow_ratio
            extra = max(0.0, target_dur - usable_video_dur * slow_ratio) + 0.1
            v_chain.append(f"tpad=stop_mode=clone:stop_duration={extra:.3f}")

        v_chain.extend([f"trim=duration={target_dur:.3f}", "setpts=PTS-STARTPTS", "format=yuv420p"])
        filter_parts.append(f"[0:v]{','.join(v_chain)}[vout]")

    # 构建本镜音轨（始终输出 48kHz stereo [aout]，精确对齐 target_dur）
    input_idx = 1
    audio_idx: int | None = None
    if audio_path is not None:
        cmd.extend(["-i", str(audio_path)])
        audio_idx = input_idx
        input_idx += 1

    # 始终附加一个静音基底防止极端情况缺音轨
    cmd.extend(["-f", "lavfi", "-t", f"{target_dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
    null_idx = input_idx

    has_vid_audio = (not is_image) and bool(media_meta.get("has_audio"))

    if shot.audio_mode == "mute":
        filter_parts.append(f"[{null_idx}:a]atrim=duration={target_dur:.3f},asetpts=PTS-STARTPTS[aout]")
    elif shot.audio_mode == "keep_video_audio":
        if has_vid_audio:
            va = ["aresample=48000", "aformat=channel_layouts=stereo"]
            if abs(video_speed - 1.0) > 0.02:
                va.append(_atempo_chain(video_speed))
            va.extend(
                [
                    f"volume={shot.video_audio_volume:.3f}",
                    "apad",
                    f"atrim=duration={target_dur:.3f}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            filter_parts.append(f"[0:a]{','.join(va)}[aout]")
        else:
            filter_parts.append(f"[{null_idx}:a]atrim=duration={target_dur:.3f},asetpts=PTS-STARTPTS[aout]")
    elif shot.audio_mode == "mix" and audio_idx is not None:
        # 保留低音量原声 + 叠加配音
        filter_parts.append(
            f"[{audio_idx}:a]aresample=48000,aformat=channel_layouts=stereo,adelay=40|40,apad,atrim=duration={target_dur:.3f},asetpts=PTS-STARTPTS[avoice]"
        )
        if has_vid_audio:
            va = ["aresample=48000", "aformat=channel_layouts=stereo"]
            if abs(video_speed - 1.0) > 0.02:
                va.append(_atempo_chain(video_speed))
            va.extend(
                [
                    f"volume={min(shot.video_audio_volume, 0.35):.3f}",
                    "apad",
                    f"atrim=duration={target_dur:.3f}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            filter_parts.append(f"[0:a]{','.join(va)}[abg]")
            filter_parts.append("[avoice][abg]amix=inputs=2:duration=first:normalize=0[aout]")
        else:
            filter_parts.append("[avoice]anull[aout]")
    else:
        # tts_or_upload（默认：使用配音，视频片段静音；若未配音则补静音）
        if audio_idx is not None:
            filter_parts.append(
                f"[{audio_idx}:a]aresample=48000,aformat=channel_layouts=stereo,adelay=40|40,apad,atrim=duration={target_dur:.3f},asetpts=PTS-STARTPTS[aout]"
            )
        else:
            filter_parts.append(f"[{null_idx}:a]atrim=duration={target_dur:.3f},asetpts=PTS-STARTPTS[aout]")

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
            "fast",
            "-crf",
            "18",
            "-r",
            str(fps),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(seg_out),
        ]
    )
    _run_ffmpeg(cmd, cwd=tmp_dir)
    actual_dur = probe_media(seg_out)["duration_sec"]
    return PreparedSegment(shot=shot, video_path=seg_out, duration_sec=actual_dur)


def _concat_with_transitions(segments: list[PreparedSegment], tmp_dir: Path, fps: int) -> tuple[Path, float]:
    """按分镜级转场拼接全部片段，并精确回填每个镜头在总成片中的起止时间。"""
    merged_path = tmp_dir / "merged_raw.mp4"
    if len(segments) == 1:
        segments[0].timeline_start = 0.0
        segments[0].timeline_end = segments[0].duration_sec
        shutil.copy2(segments[0].video_path, merged_path)
        return merged_path, segments[0].duration_sec

    cmd: list[str] = ["ffmpeg", "-y"]
    for seg in segments:
        cmd.extend(["-i", seg.video_path.name])

    filters: list[str] = []
    # 统一所有输入流的时间基（避免 concat 改变 timebase 导致后续 xfade 报错）
    tb = f"1/{fps * 1000}"
    for i in range(len(segments)):
        filters.append(f"[{i}:v]fps={fps},settb={tb},setpts=PTS-STARTPTS[sv{i}]")
        filters.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[sa{i}]")

    segments[0].timeline_start = 0.0
    segments[0].timeline_end = segments[0].duration_sec
    acc_dur = segments[0].duration_sec
    cur_v = "[sv0]"
    cur_a = "[sa0]"

    for i in range(1, len(segments)):
        prev_shot = segments[i - 1].shot
        seg_i = segments[i]
        trans = prev_shot.transition_out
        nv = f"[v{i}]"
        na = f"[a{i}]"

        if trans in ("flash_white", "fade"):
            td = min(
                max(0.10, prev_shot.transition_duration_sec),
                segments[i - 1].duration_sec * 0.35,
                seg_i.duration_sec * 0.35,
            )
            offset = max(0.0, acc_dur - td)
            xfade_name = "fadewhite" if trans == "flash_white" else "fade"
            filters.append(
                f"{cur_v}[sv{i}]xfade=transition={xfade_name}:duration={td:.3f}:offset={offset:.3f},settb={tb}{nv}"
            )
            filters.append(f"{cur_a}[sa{i}]acrossfade=d={td:.3f}:c1=tri:c2=tri{na}")
            seg_i.timeline_start = round(offset, 3)
            acc_dur = round(offset + seg_i.duration_sec, 3)
            seg_i.timeline_end = acc_dur
        else:
            filters.append(f"{cur_v}{cur_a}[sv{i}][sa{i}]concat=n=2:v=1:a=1[cv{i}]{na}")
            filters.append(f"[cv{i}]fps={fps},settb={tb}{nv}")
            seg_i.timeline_start = round(acc_dur, 3)
            acc_dur = round(acc_dur + seg_i.duration_sec, 3)
            seg_i.timeline_end = acc_dur

        cur_v = nv
        cur_a = na

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            cur_v,
            "-map",
            cur_a,
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-r",
            str(fps),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            merged_path.name,
        ]
    )
    _run_ffmpeg(cmd, cwd=tmp_dir)
    final_dur = probe_media(merged_path)["duration_sec"]
    return merged_path, final_dur


def _resolve_sfx_file(shot: Shot) -> Path | None:
    sfx_name = (shot.sfx_name or "auto").strip()
    if sfx_name in ("none", "off", ""):
        return None
    if sfx_name == "auto":
        sfx_name = BEAT_DEFAULT_SFX.get(shot.beat, "")
    if not sfx_name:
        return None
    p = SFX_DIR / sfx_name
    return p if p.exists() else None


def render_project(
    project_id: str,
    allow_placeholder: bool = False,
    output_name: str | None = None,
) -> dict[str, Any]:
    """执行端到端全自动剪辑，输出 9:16 或 16:9 最终成片 MP4。"""
    ensure_builtin_audio_library()
    project = load_project(project_id)
    if not project.shots:
        raise ValueError("当前项目没有任何分镜，无法剪辑成片。")

    width, height = ASPECT_DIMENSIONS.get(project.aspect_ratio, (1080, 1920))
    fps = project.fps or 30
    ordered_shots = sorted(project.shots, key=lambda s: s.order)

    root = project_dir(project_id)
    out_dir = root / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    final_name = output_name or f"{project.project_id}_{stamp}.mp4"
    final_out = out_dir / final_name

    with tempfile.TemporaryDirectory(prefix="drama_render_") as td:
        tmp_dir = Path(td)

        # 1. 逐镜头归一化
        segments: list[PreparedSegment] = []
        for idx, shot in enumerate(ordered_shots):
            seg = _prepare_shot_segment(
                project=project,
                shot=shot,
                idx=idx,
                width=width,
                height=height,
                fps=fps,
                tmp_dir=tmp_dir,
                allow_placeholder=allow_placeholder,
            )
            segments.append(seg)

        # 2. 按转场拼接并回填精准时间轴
        merged_video, total_dur = _concat_with_transitions(segments, tmp_dir, fps)

        # 3. 生成 ASS 高亮字幕与顶部悬念大标题（纯 ASCII 文件名避免 libass 中文路径转义问题）
        ass_path = tmp_dir / "subtitles.ass"
        build_ass_subtitles(project, segments, width, height, ass_path)
        shutil.copy2(ass_path, out_dir / f"{Path(final_name).stem}.ass")

        # 4. 最终包装合成：烧录 ASS + BGM Sidechain 闪避 + 反转节点 SFX 混音
        rs = project.render_settings
        cmd: list[str] = ["ffmpeg", "-y", "-i", merged_video.name]
        next_idx = 1

        # BGM
        bgm_idx: int | None = None
        if rs.bgm_path:
            bgm_file = resolve_project_file(project_id, rs.bgm_path)
            if bgm_file is None:
                alt = BGM_DIR / rs.bgm_path
                if alt.exists():
                    bgm_file = alt
            if bgm_file is not None:
                local_bgm = tmp_dir / f"bgm{bgm_file.suffix.lower()}"
                shutil.copy2(bgm_file, local_bgm)
                cmd.extend(["-stream_loop", "-1", "-i", local_bgm.name])
                bgm_idx = next_idx
                next_idx += 1

        # SFX 节点列表
        sfx_entries: list[tuple[int, int]] = []  # (input_idx, delay_ms)
        for idx, seg in enumerate(segments):
            sfx_file = _resolve_sfx_file(seg.shot)
            if sfx_file is not None:
                local_sfx = tmp_dir / f"sfx_{idx:02d}{sfx_file.suffix.lower()}"
                shutil.copy2(sfx_file, local_sfx)
                cmd.extend(["-i", local_sfx.name])
                delay_ms = max(0, int(round(seg.timeline_start * 1000)))
                sfx_entries.append((next_idx, delay_ms))
                next_idx += 1

        filter_parts: list[str] = []

        # 视频滤镜：仅当开启字幕或顶部标题时烧录 ASS
        need_ass = rs.subtitle_enabled or (rs.top_banner_enabled and bool(rs.top_banner_text.strip()))
        if need_ass:
            filter_parts.append("[0:v]ass=subtitles.ass,format=yuv420p[vfinal]")
            v_map = "[vfinal]"
        else:
            v_map = "0:v"

        # 音频总混音滤镜
        mix_labels: list[str] = []
        if bgm_idx is not None and rs.bgm_ducking:
            filter_parts.append("[0:a]asplit=2[voice_main][voice_sc]")
            fade_st = max(0.0, total_dur - 1.5)
            filter_parts.append(
                f"[{bgm_idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                f"atrim=duration={total_dur:.3f},afade=t=out:st={fade_st:.3f}:d=1.5,"
                f"volume={rs.bgm_volume:.3f}[bgm_pre]"
            )
            filter_parts.append(
                "[bgm_pre][voice_sc]sidechaincompress=threshold=0.03:ratio=6:attack=35:release=350:makeup=1[bgm_duck]"
            )
            mix_labels.extend(["[voice_main]", "[bgm_duck]"])
        elif bgm_idx is not None:
            fade_st = max(0.0, total_dur - 1.5)
            filter_parts.append(
                f"[{bgm_idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                f"atrim=duration={total_dur:.3f},afade=t=out:st={fade_st:.3f}:d=1.5,"
                f"volume={rs.bgm_volume:.3f}[bgm_flat]"
            )
            mix_labels.extend(["[0:a]", "[bgm_flat]"])
        else:
            mix_labels.append("[0:a]")

        for k, (s_idx, delay_ms) in enumerate(sfx_entries):
            lbl = f"[sfx{k}]"
            filter_parts.append(
                f"[{s_idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                f"volume={rs.sfx_volume:.3f},adelay={delay_ms}|{delay_ms}{lbl}"
            )
            mix_labels.append(lbl)

        if len(mix_labels) > 1:
            filter_parts.append(
                f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:normalize=0,"
                f"alimiter=limit=0.95[afinal]"
            )
            a_map = "[afinal]"
        else:
            filter_parts.append("[0:a]alimiter=limit=0.95[afinal]")
            a_map = "[afinal]"

        local_final = tmp_dir / "final_out.mp4"
        cmd.extend(
            [
                "-filter_complex",
                ";".join(filter_parts),
                "-map",
                v_map,
                "-map",
                a_map,
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "19",
                "-r",
                str(fps),
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                local_final.name,
            ]
        )
        _run_ffmpeg(cmd, cwd=tmp_dir)
        shutil.copy2(local_final, final_out)

    out_meta = probe_media(final_out)
    rel_out = final_out.relative_to(root).as_posix()
    project.last_output_video = rel_out
    project.last_render_at = utc_now_iso()
    save_project(project)

    return {
        "project_id": project_id,
        "output_path": str(final_out),
        "relative_path": rel_out,
        "duration_sec": out_meta["duration_sec"],
        "width": out_meta["width"],
        "height": out_meta["height"],
        "fps": out_meta["fps"],
        "has_audio": out_meta["has_audio"],
        "shot_timeline": [
            {
                "shot_id": s.shot.shot_id,
                "start": s.timeline_start,
                "end": s.timeline_end,
            }
            for s in segments
        ],
    }
