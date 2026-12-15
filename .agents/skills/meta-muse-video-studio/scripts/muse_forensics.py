#!/usr/bin/env python3
"""Meta Muse Video 1:1 remake & script forensics utility.

Features:
1. `analyze`: Probes exact resolution/fps/duration/audio, detects scene cuts,
   exports ASCII-safe clean first frame(s) (auto-skipping black frames),
   builds a timestamped contact sheet, draws 10% coordinate grids on key frames,
   extracts 16k mono WAV, and estimates audio energy peaks & BPM.
2. `compare`: Extracts paired frames from original video vs. Muse output at the
   same timestamps with 10% coordinate grids for targeted single-dimension fixes.

Dependencies: standard library + numpy + Pillow + optional scenedetect + system ffmpeg/ffprobe.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont


def _run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def _slugify_ascii(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
    return cleaned[:48] if cleaned else "video_clip"


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str == "0/0":
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return 0.0


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNSMono.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def probe_video(video_path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(video_path),
    ]
    res = _run_cmd(cmd)
    raw = json.loads(res.stdout)
    streams = raw.get("streams", [])
    fmt = raw.get("format", {})

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        raise RuntimeError(f"No video stream found in {video_path}")

    width = int(v_stream.get("width", 0))
    height = int(v_stream.get("height", 0))
    # Handle rotation metadata if present
    rotation = 0
    for side in v_stream.get("side_data_list", []):
        if "rotation" in side:
            try:
                rotation = int(side["rotation"])
            except (TypeError, ValueError):
                pass
    if abs(rotation) in (90, 270):
        width, height = height, width

    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    fps = _parse_fps(v_stream.get("avg_frame_rate")) or _parse_fps(
        v_stream.get("r_frame_rate")
    )

    if width and height:
        g = math.gcd(width, height)
        ratio_exact = f"{width // g}:{height // g}"
        ratio_val = width / height
        if abs(ratio_val - 9 / 16) < 0.08:
            muse_aspect = "9:16"
        elif abs(ratio_val - 16 / 9) < 0.08:
            muse_aspect = "16:9"
        else:
            muse_aspect = "9:16" if height >= width else "16:9"
    else:
        ratio_exact = "unknown"
        muse_aspect = "9:16"

    return {
        "source_path": str(video_path.resolve()),
        "width": width,
        "height": height,
        "aspect_exact": ratio_exact,
        "muse_aspect": muse_aspect,
        "fps": fps,
        "duration_sec": round(duration, 3),
        "video_codec": v_stream.get("codec_name", "unknown"),
        "has_audio": a_stream is not None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "audio_sample_rate": int(a_stream["sample_rate"])
        if a_stream and a_stream.get("sample_rate")
        else None,
        "audio_channels": int(a_stream["channels"])
        if a_stream and a_stream.get("channels")
        else None,
    }


def detect_scenes(
    video_path: Path, duration_sec: float, threshold: float = 27.0
) -> list[dict[str, Any]]:
    scenes: list[tuple[float, float]] = []
    try:
        from scenedetect import ContentDetector, SceneManager, open_video

        video = open_video(str(video_path))
        manager = SceneManager()
        manager.add_detector(ContentDetector(threshold=threshold))
        manager.detect_scenes(video, show_progress=False)
        raw_scenes = manager.get_scene_list()
        for start_tc, end_tc in raw_scenes:
            s = round(float(start_tc.seconds), 3)
            e = round(float(end_tc.seconds), 3)
            if e > s:
                scenes.append((s, e))
    except Exception:
        scenes = []

    if not scenes:
        scenes = [(0.0, round(duration_sec, 3))]

    return [
        {
            "scene_index": idx,
            "start_sec": s,
            "end_sec": e,
            "duration_sec": round(e - s, 3),
        }
        for idx, (s, e) in enumerate(scenes, start=1)
    ]


def recommend_segments(
    scenes: list[dict[str, Any]], duration_sec: float, max_seg: float = 10.0
) -> list[dict[str, Any]]:
    if duration_sec <= max_seg + 0.05:
        return [
            {
                "segment_index": 1,
                "start_sec": 0.0,
                "end_sec": round(duration_sec, 3),
                "duration_sec": round(duration_sec, 3),
                "strategy": "single_clip",
            }
        ]

    # Split any single scene longer than max_seg evenly first
    atomic: list[tuple[float, float, str]] = []
    for sc in scenes:
        s, e, d = sc["start_sec"], sc["end_sec"], sc["duration_sec"]
        if d <= max_seg:
            atomic.append((s, e, "scene_aligned"))
        else:
            n = math.ceil(d / max_seg)
            step = d / n
            for i in range(n):
                sub_s = round(s + i * step, 3)
                sub_e = round(e if i == n - 1 else s + (i + 1) * step, 3)
                atomic.append((sub_s, sub_e, "even_split_long_shot"))

    # Greedily merge adjacent short atomic pieces up to max_seg
    merged: list[dict[str, Any]] = []
    cur_s, cur_e, cur_strat = atomic[0]
    for s, e, strat in atomic[1:]:
        if (e - cur_s) <= max_seg and cur_strat == "scene_aligned" and strat == "scene_aligned":
            cur_e = e
        else:
            merged.append(
                {
                    "segment_index": len(merged) + 1,
                    "start_sec": round(cur_s, 3),
                    "end_sec": round(cur_e, 3),
                    "duration_sec": round(cur_e - cur_s, 3),
                    "strategy": cur_strat,
                }
            )
            cur_s, cur_e, cur_strat = s, e, strat
    merged.append(
        {
            "segment_index": len(merged) + 1,
            "start_sec": round(cur_s, 3),
            "end_sec": round(cur_e, 3),
            "duration_sec": round(cur_e - cur_s, 3),
            "strategy": cur_strat,
        }
    )
    return merged


def _extract_single_frame(video_path: Path, ts: float, out_path: Path) -> bool:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, ts):.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        str(out_path),
    ]
    res = _run_cmd(cmd, check=False)
    return res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0


def _frame_stats(img_path: Path) -> tuple[float, float]:
    with Image.open(img_path) as im:
        gray = np.asarray(im.convert("L"), dtype=np.float32)
    luma_mean = float(gray.mean())
    gx = np.diff(gray, axis=1)
    gy = np.diff(gray, axis=0)
    sharpness = float(np.mean(gx * gx) + np.mean(gy * gy))
    return round(luma_mean, 2), round(sharpness, 2)


def extract_clean_frame(
    video_path: Path,
    target_sec: float,
    out_path: Path,
    duration_sec: float,
    scan_window: float = 0.8,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        chosen_ts = min(max(0.0, target_sec), max(0.0, duration_sec - 0.05))
        cand_path = tmp_dir / "cand.png"
        ok = _extract_single_frame(video_path, chosen_ts, cand_path)
        if not ok:
            raise RuntimeError(f"Failed to extract frame at {chosen_ts}s from {video_path}")

        luma, sharp = _frame_stats(cand_path)
        black_skipped = False

        if luma < 18.0:
            # Scan forward to skip initial black fade-in
            t = chosen_ts + 0.05
            end_t = min(duration_sec - 0.05, chosen_ts + scan_window)
            while t <= end_t:
                probe_path = tmp_dir / f"scan_{t:.2f}.png"
                if _extract_single_frame(video_path, t, probe_path):
                    l2, s2 = _frame_stats(probe_path)
                    if l2 >= 20.0:
                        cand_path = probe_path
                        chosen_ts = round(t, 3)
                        luma, sharp = l2, s2
                        black_skipped = True
                        break
                t += 0.05

        shutil.copy2(cand_path, out_path)
        return {
            "path": str(out_path),
            "filename": out_path.name,
            "requested_sec": round(target_sec, 3),
            "actual_sec": round(chosen_ts, 3),
            "luma_mean": luma,
            "sharpness": sharp,
            "black_frame_skipped": black_skipped,
        }


def draw_grid_overlay(src_img: Path, out_img: Path, header_text: str) -> None:
    with Image.open(src_img) as base:
        im = base.convert("RGBA")
    w, h = im.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    font_size = max(12, int(min(w, h) * 0.022))
    font = _load_font(font_size)
    header_font = _load_font(max(14, int(min(w, h) * 0.028)))

    for pct in range(10, 100, 10):
        is_center = pct == 50
        color = (0, 255, 255, 210) if is_center else (255, 70, 70, 165)
        line_w = 2 if is_center else 1

        # Horizontal line (height %)
        y = int(round(h * pct / 100.0))
        draw.line([(0, y), (w, y)], fill=color, width=line_w)
        label_y = f"Y{pct}%"
        bbox = draw.textbbox((0, 0), label_y, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.rectangle([4, max(0, y - th - 4), 10 + tw, y], fill=(0, 0, 0, 170))
        draw.text((7, max(0, y - th - 3)), label_y, fill=(255, 255, 255, 240), font=font)

        # Vertical line (width %)
        x = int(round(w * pct / 100.0))
        draw.line([(x, 0), (x, h)], fill=color, width=line_w)
        label_x = f"X{pct}%"
        bbox_x = draw.textbbox((0, 0), label_x, font=font)
        twx, thx = bbox_x[2] - bbox_x[0], bbox_x[3] - bbox_x[1]
        bx0 = min(w - twx - 6, max(2, x + 3))
        draw.rectangle([bx0, h - thx - 8, bx0 + twx + 4, h - 2], fill=(0, 0, 0, 170))
        draw.text((bx0 + 2, h - thx - 7), label_x, fill=(255, 255, 255, 240), font=font)

    # Top badge
    hbbox = draw.textbbox((0, 0), header_text, font=header_font)
    htw, hth = hbbox[2] - hbbox[0], hbbox[3] - hbbox[1]
    draw.rectangle([8, 8, 22 + htw, 18 + hth], fill=(0, 0, 0, 200))
    draw.text((15, 12), header_text, fill=(255, 240, 120, 255), font=header_font)

    combined = Image.alpha_composite(im, overlay).convert("RGB")
    combined.save(out_img)


def build_contact_sheet(
    video_path: Path,
    duration_sec: float,
    out_path: Path,
    fps: float = 2.0,
    thumb_w: int = 320,
    cols: int = 4,
    max_frames: int = 48,
) -> dict[str, Any]:
    effective_fps = fps
    est_count = int(math.floor(duration_sec * effective_fps)) + 1
    if est_count > max_frames and duration_sec > 0:
        effective_fps = round((max_frames - 1) / duration_sec, 3)

    step = 1.0 / max(effective_fps, 0.1)
    timestamps: list[float] = []
    t = 0.0
    while t < max(0.01, duration_sec - 0.04) and len(timestamps) < max_frames - 1:
        timestamps.append(round(t, 3))
        t += step
    tail_t = round(max(0.0, duration_sec - 0.05), 3)
    if not timestamps or abs(tail_t - timestamps[-1]) >= 0.15:
        timestamps.append(tail_t)

    thumbs: list[tuple[float, Image.Image]] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for i, ts in enumerate(timestamps):
            p = tmp_dir / f"f_{i:03d}.jpg"
            if _extract_single_frame(video_path, ts, p):
                with Image.open(p) as im:
                    im_rgb = im.convert("RGB")
                    scale = thumb_w / im_rgb.width
                    th = max(1, int(round(im_rgb.height * scale)))
                    thumbs.append((ts, im_rgb.resize((thumb_w, th), Image.Resampling.LANCZOS)))

    if not thumbs:
        raise RuntimeError("Failed to build contact sheet: no frames extracted.")

    cell_w, cell_h = thumbs[0][1].size
    rows = math.ceil(len(thumbs) / cols)
    pad = 8
    sheet_w = cols * cell_w + (cols + 1) * pad
    sheet_h = rows * cell_h + (rows + 1) * pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), (20, 20, 24))
    draw = ImageDraw.Draw(sheet)
    font = _load_font(18)

    for idx, (ts, im) in enumerate(thumbs):
        r, c = divmod(idx, cols)
        x0 = pad + c * (cell_w + pad)
        y0 = pad + r * (cell_h + pad)
        sheet.paste(im, (x0, y0))
        tag = f"#{idx + 1:02d}  {ts:05.2f}s"
        bbox = draw.textbbox((0, 0), tag, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.rectangle([x0 + 6, y0 + 6, x0 + 16 + tw, y0 + 14 + th], fill=(0, 0, 0))
        draw.text((x0 + 11, y0 + 9), tag, fill=(255, 240, 100), font=font)

    sheet.save(out_path, quality=90)
    return {
        "path": str(out_path),
        "filename": out_path.name,
        "frame_count": len(thumbs),
        "effective_fps": effective_fps,
        "timestamps_sec": [ts for ts, _ in thumbs],
    }


def analyze_audio(video_path: Path, out_wav: Path, has_audio: bool) -> dict[str, Any]:
    if not has_audio:
        return {
            "has_audio": False,
            "wav_path": None,
            "audio_hint": "no_audio_stream",
            "peaks": [],
            "estimated_bpm": None,
        }

    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(out_wav),
    ]
    _run_cmd(cmd)

    with wave.open(str(out_wav), "rb") as wf:
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size == 0:
        return {
            "has_audio": True,
            "wav_path": str(out_wav),
            "audio_hint": "empty_audio",
            "peaks": [],
            "estimated_bpm": None,
        }

    # 50ms hop energy envelope
    hop = max(1, int(sr * 0.05))
    n_win = max(1, samples.size // hop)
    trimmed = samples[: n_win * hop].reshape(n_win, hop)
    rms = np.sqrt(np.mean(trimmed * trimmed, axis=1) + 1e-12)
    db = 20.0 * np.log10(rms)

    median_db = float(np.median(db))
    max_db = float(np.max(db))
    mean_db = float(np.mean(db))
    silence_ratio = float(np.mean(db < -45.0))

    # Peak detection: local max exceeding median by >= 6 dB (or >= -18 dBFS if very quiet)
    peaks: list[dict[str, float]] = []
    min_gap_win = int(round(0.35 / 0.05))
    last_idx = -min_gap_win
    for i in range(1, n_win - 1):
        delta = float(db[i] - median_db)
        if (
            db[i] >= db[i - 1]
            and db[i] > db[i + 1]
            and delta >= 5.5
            and db[i] > -35.0
            and (i - last_idx) >= min_gap_win
        ):
            peaks.append(
                {
                    "time_sec": round(i * 0.05, 2),
                    "db": round(float(db[i]), 1),
                    "delta_over_median_db": round(delta, 1),
                }
            )
            last_idx = i

    # Rough BPM via onset autocorrelation on 20ms grid (range 70..180 BPM)
    est_bpm: float | None = None
    bpm_conf = 0.0
    hop_bpm = max(1, int(sr * 0.02))
    nb = samples.size // hop_bpm
    if nb >= 100 and silence_ratio < 0.85:
        env = np.sqrt(np.mean(samples[: nb * hop_bpm].reshape(nb, hop_bpm) ** 2, axis=1) + 1e-12)
        onset = np.maximum(0.0, np.diff(env))
        if float(onset.max()) > 1e-5:
            onset = onset - onset.mean()
            ac = np.correlate(onset, onset, mode="full")[onset.size - 1 :]
            if ac[0] > 0:
                ac = ac / ac[0]
                # lag range for 70..180 BPM on 0.02s grid => 0.333s..0.857s => lags 17..43
                min_lag = max(1, int(round((60.0 / 180.0) / 0.02)))
                max_lag = min(ac.size - 1, int(round((60.0 / 70.0) / 0.02)))
                if max_lag > min_lag:
                    seg = ac[min_lag : max_lag + 1]
                    best_offset = int(np.argmax(seg))
                    best_lag = min_lag + best_offset
                    bpm_conf = round(float(seg[best_offset]), 3)
                    if bpm_conf >= 0.12:
                        est_bpm = round(60.0 / (best_lag * 0.02), 1)

    if silence_ratio > 0.85 or max_db < -35.0:
        hint = "quiet_ambience_or_breath"
    elif est_bpm is not None and bpm_conf >= 0.22:
        hint = "rhythmic_music_or_beat_driven"
    else:
        hint = "dialogue_foley_or_mixed_audio_listen_to_verify"

    return {
        "has_audio": True,
        "wav_path": str(out_wav),
        "wav_filename": out_wav.name,
        "duration_sec": round(samples.size / sr, 3),
        "mean_db": round(mean_db, 1),
        "median_db": round(median_db, 1),
        "max_db": round(max_db, 1),
        "silence_ratio": round(silence_ratio, 3),
        "estimated_bpm": est_bpm,
        "beat_interval_sec": round(60.0 / est_bpm, 2) if est_bpm else None,
        "bpm_confidence": bpm_conf,
        "audio_hint": hint,
        "peaks": peaks[:20],
    }


def write_markdown_report(data: dict[str, Any], out_md: Path) -> None:
    meta = data["meta"]
    scenes = data["scenes"]
    segs = data["recommended_segments"]
    audio = data["audio"]
    warnings = data["muse_warnings"]

    lines = [
        f"# Meta Muse Video 取证报告（{data['job_slug']}）",
        "",
        "## 1. 视频硬参数",
        f"- 原片路径：`{meta['source_path']}`",
        f"- 实测分辨率：`{meta['width']}x{meta['height']}`（比例 `{meta['aspect_exact']}`，Muse 目标比例 `{meta['muse_aspect']}`）",
        f"- 实测帧率：`{meta['fps']} fps`（Muse 原生上限 `720p / 24fps`）",
        f"- 精确时长：`{meta['duration_sec']:.3f} s`",
        f"- 镜头数量：`{len(scenes)}` 镜（{'一镜到底' if len(scenes) == 1 else '多镜头硬切'}）",
        "",
        "## 2. Muse 兼容预警",
    ]
    if warnings:
        for w in warnings:
            lines.append(f"- ⚠️ {w}")
    else:
        lines.append("- ✅ 时长与比例在 Muse 原生单段能力内，可直接按档位写词。")

    lines += ["", "## 3. 镜头切点与推荐分段（每段 ≤ 10.0s）"]
    lines.append("| 序号 | 类型 | 起始(s) | 结束(s) | 时长(s) | 说明 |")
    lines.append("|---|---|---|---|---|---|")
    for sc in scenes:
        lines.append(
            f"| Scene {sc['scene_index']:02d} | 原片切镜 | {sc['start_sec']:.2f} | {sc['end_sec']:.2f} | {sc['duration_sec']:.2f} | 自动检测 |"
        )
    for sg in segs:
        lines.append(
            f"| Seg {sg['segment_index']:02d} | Muse 建议分段 | {sg['start_sec']:.2f} | {sg['end_sec']:.2f} | {sg['duration_sec']:.2f} | {sg['strategy']} |"
        )

    lines += [
        "",
        "## 4. 纯英文首帧与 10% 网格图（可直接核验与上传）",
        f"- 主首帧：`{data['first_frame']['filename']}`（实截 `{data['first_frame']['actual_sec']:.2f}s`，亮度 `{data['first_frame']['luma_mean']}`，跳过黑屏：`{data['first_frame']['black_frame_skipped']}`）",
        f"- 接触表：`{data['contact_sheet']['filename']}`（共 `{data['contact_sheet']['frame_count']}` 帧，采样 `{data['contact_sheet']['effective_fps']} fps`）",
    ]
    for sf in data.get("segment_first_frames", []):
        lines.append(
            f"- 分段首帧：`{sf['filename']}`（请求 `{sf['requested_sec']:.2f}s` → 实截 `{sf['actual_sec']:.2f}s`，请肉眼确认未眨眼/无水印）"
        )
    for g in data.get("grid_frames", []):
        lines.append(f"- 10% 坐标网格图：`{g['filename']}`（`t={g['time_sec']:.2f}s`，{g['note']}）")

    lines += ["", "## 5. 音频与节拍取证"]
    if not audio["has_audio"]:
        lines.append("- 原片无音轨；Muse 提示词必须显式写清环境底噪/无配乐，防止模型随机脑补。")
    else:
        lines.append(f"- 16k 音轨：`{audio['wav_filename']}`（均值 `{audio['mean_db']} dB`，中位 `{audio['median_db']} dB`，峰值 `{audio['max_db']} dB`，静音比 `{audio['silence_ratio']}`）")
        lines.append(
            f"- 节拍估算：`{audio['estimated_bpm']} BPM`（节拍间隔 `{audio['beat_interval_sec']}s`，置信度 `{audio['bpm_confidence']}`，初判：`{audio['audio_hint']}`）"
        )
        if audio["peaks"]:
            peak_str = ", ".join(
                f"{p['time_sec']:.2f}s (+{p['delta_over_median_db']:.1f}dB)"
                for p in audio["peaks"][:10]
            )
            lines.append(f"- 强拍/瞬态峰值：{peak_str}")
        else:
            lines.append("- 未检出显著能量突发峰值（偏向平稳底噪、轻呼吸或均匀人声）。")

    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def cmd_analyze(args: argparse.Namespace) -> int:
    video_path = Path(args.video).expanduser().resolve()
    if not video_path.exists():
        print(f"Error: video file not found: {video_path}", file=sys.stderr)
        return 1

    slug = _slugify_ascii(args.name or video_path.stem)
    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else (Path.cwd() / "projects" / "muse_forensics" / slug)
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    meta = probe_video(video_path)
    duration = meta["duration_sec"]
    scenes = detect_scenes(video_path, duration, threshold=args.scene_threshold)
    segs = recommend_segments(scenes, duration, max_seg=args.max_seg)

    warnings: list[str] = []
    if meta["width"] > 1280 or meta["height"] > 1280 or meta["fps"] > 24.5:
        warnings.append(
            f"原片为 {meta['width']}x{meta['height']} @ {meta['fps']}fps，Meta Muse Video 原生上限为 720p / 24fps，提示词勿堆砌无效 4K/60fps 词。"
        )
    if duration > args.max_seg + 0.05:
        warnings.append(
            f"原片时长 {duration:.2f}s 超过 Muse 单段 10 秒硬顶，必须拆分为 {len(segs)} 段生成，并用 ffmpeg concat 拼接。"
        )
    if len(segs) >= 3:
        warnings.append("拆分超过 2 段，跨段人脸与服装漂移风险升高，请严格复用逐字一致的【主体与穿搭锁定】段落并使用干净接续帧。")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", video_path.name):
        warnings.append("原视频文件名含非 ASCII 字符，已自动输出纯英文首帧文件（防 Muse 上传 HTTP 400）。")

    first_frame_path = out_dir / "first_frame_clean.png"
    first_frame_info = extract_clean_frame(video_path, 0.0, first_frame_path, duration)

    seg_first_frames: list[dict[str, Any]] = []
    if len(segs) > 1:
        for sg in segs:
            sf_path = out_dir / f"seg{sg['segment_index']:02d}_first_frame.png"
            sf_info = extract_clean_frame(video_path, sg["start_sec"], sf_path, duration)
            sf_info["segment_index"] = sg["segment_index"]
            seg_first_frames.append(sf_info)

    contact_info = build_contact_sheet(
        video_path,
        duration,
        out_dir / "contact_sheet.jpg",
        fps=args.fps,
    )

    # Key frame 10% coordinate grids
    grid_targets: list[tuple[float, str]] = [
        (first_frame_info["actual_sec"], "start_frame"),
        (round(duration * 0.5, 2), "mid_frame"),
        (round(max(0.0, duration - 0.25), 2), "end_frame"),
    ]
    for sc in scenes[1:4]:
        grid_targets.append((round(min(duration - 0.05, sc["start_sec"] + 0.15), 2), f"scene_{sc['scene_index']:02d}_start"))

    # Deduplicate close timestamps
    dedup_targets: list[tuple[float, str]] = []
    for ts, note in sorted(grid_targets, key=lambda x: x[0]):
        if not dedup_targets or abs(ts - dedup_targets[-1][0]) >= 0.35:
            dedup_targets.append((ts, note))

    grid_frames: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for idx, (ts, note) in enumerate(dedup_targets[:6], start=1):
            raw_f = tmp_dir / f"raw_{idx}.png"
            if _extract_single_frame(video_path, ts, raw_f):
                tag_ts = f"{ts:05.2f}".replace(".", "_")
                grid_out = out_dir / f"grid_{idx:02d}_t{tag_ts}s.png"
                draw_grid_overlay(raw_f, grid_out, f"t={ts:.2f}s ({note})")
                grid_frames.append(
                    {
                        "path": str(grid_out),
                        "filename": grid_out.name,
                        "time_sec": ts,
                        "note": note,
                    }
                )

    audio_info = analyze_audio(video_path, out_dir / "audio_16k.wav", meta["has_audio"])

    payload = {
        "job_slug": slug,
        "out_dir": str(out_dir),
        "meta": meta,
        "muse_warnings": warnings,
        "scenes": scenes,
        "recommended_segments": segs,
        "first_frame": first_frame_info,
        "segment_first_frames": seg_first_frames,
        "contact_sheet": contact_info,
        "grid_frames": grid_frames,
        "audio": audio_info,
    }

    (out_dir / "forensics.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_markdown_report(payload, out_dir / "forensics_report.md")

    print(json.dumps({"status": "ok", "out_dir": str(out_dir), "report": str(out_dir / "forensics_report.md")}, ensure_ascii=False))
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    orig_path = Path(args.orig).expanduser().resolve()
    muse_path = Path(args.muse).expanduser().resolve()
    if not orig_path.exists() or not muse_path.exists():
        print("Error: both orig and muse videos must exist.", file=sys.stderr)
        return 1

    orig_meta = probe_video(orig_path)
    muse_meta = probe_video(muse_path)
    max_t = min(orig_meta["duration_sec"], muse_meta["duration_sec"])

    if args.times:
        times = [float(x.strip()) for x in args.times.split(",") if x.strip()]
    else:
        n = 5
        times = [round(i * max(0.0, max_t - 0.15) / (n - 1), 2) for i in range(n)]

    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else (Path.cwd() / "projects" / "muse_forensics" / f"compare_{_slugify_ascii(orig_path.stem)}")
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    pairs: list[Image.Image] = []
    target_h = 640
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for idx, ts in enumerate(times):
            f_o = tmp_dir / f"orig_{idx}.png"
            f_m = tmp_dir / f"muse_{idx}.png"
            g_o = tmp_dir / f"orig_g_{idx}.png"
            g_m = tmp_dir / f"muse_g_{idx}.png"
            if not _extract_single_frame(orig_path, min(ts, max(0.0, orig_meta["duration_sec"] - 0.05)), f_o):
                continue
            if not _extract_single_frame(muse_path, min(ts, max(0.0, muse_meta["duration_sec"] - 0.05)), f_m):
                continue
            draw_grid_overlay(f_o, g_o, f"ORIG t={ts:.2f}s")
            draw_grid_overlay(f_m, g_m, f"MUSE t={ts:.2f}s")

            with Image.open(g_o) as im_o, Image.open(g_m) as im_m:
                wo = max(1, int(round(im_o.width * target_h / im_o.height)))
                wm = max(1, int(round(im_m.width * target_h / im_m.height)))
                ro = im_o.resize((wo, target_h), Image.Resampling.LANCZOS)
                rm = im_m.resize((wm, target_h), Image.Resampling.LANCZOS)
                row_img = Image.new("RGB", (wo + wm + 12, target_h), (18, 18, 22))
                row_img.paste(ro, (0, 0))
                row_img.paste(rm, (wo + 12, 0))
                pairs.append(row_img)

    if not pairs:
        print("Error: failed to extract comparison frames.", file=sys.stderr)
        return 1

    max_w = max(p.width for p in pairs)
    pad = 12
    total_h = sum(p.height for p in pairs) + pad * (len(pairs) + 1)
    canvas = Image.new("RGB", (max_w + pad * 2, total_h), (18, 18, 22))
    y = pad
    for p in pairs:
        canvas.paste(p, (pad, y))
        y += p.height + pad

    out_file = out_dir / "compare_sheet.jpg"
    canvas.save(out_file, quality=92)
    print(json.dumps({"status": "ok", "compare_sheet": str(out_file), "timestamps_sec": times}, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Meta Muse Video 1:1 remake forensics & compare tool")
    sub = parser.add_subparsers(dest="command", required=True)

    p_an = sub.add_parser("analyze", help="Extract hard metrics, clean first frame, contact sheet, 10% grids, and audio/BPM.")
    p_an.add_argument("video", help="Path to local reference MP4/MOV video")
    p_an.add_argument("--out-dir", help="Output directory (defaults to projects/muse_forensics/<ascii_slug>)")
    p_an.add_argument("--name", help="Optional ASCII slug for output folder")
    p_an.add_argument("--fps", type=float, default=2.0, help="Contact sheet sampling fps (default: 2.0)")
    p_an.add_argument("--scene-threshold", type=float, default=27.0, help="PySceneDetect ContentDetector threshold")
    p_an.add_argument("--max-seg", type=float, default=10.0, help="Max segment duration for Meta Muse Video (default: 10.0s)")
    p_an.set_defaults(func=cmd_analyze)

    p_cmp = sub.add_parser("compare", help="Build side-by-side 10% grid comparison sheet of original vs Muse output.")
    p_cmp.add_argument("orig", help="Original reference video path")
    p_cmp.add_argument("muse", help="Generated Meta Muse Video path")
    p_cmp.add_argument("--times", help="Comma-separated timestamps in seconds, e.g. 0.0,2.0,4.0")
    p_cmp.add_argument("--out-dir", help="Output directory")
    p_cmp.set_defaults(func=cmd_compare)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
