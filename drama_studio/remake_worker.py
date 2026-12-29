"""局域网复刻工作台后台执行器：自动切镜对齐帧网格、串行调用副机 H3、FFmpeg 光学精修双母版合成。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, IO, Literal

import numpy as np

from drama_studio import config
from drama_studio.analyzer import _build_contact_sheet, _detect_scenes, _extract_frame
from drama_studio.dubbing import (
    check_generating_dubbing_scripts_fast,
    cleanup_finished_dubbing_sessions,
    cleanup_old_dubbing_intermediates,
    fail_stale_generating_dubbing_scripts,
)
from drama_studio.h3_client import (
    H3WorkerNode,
    MiniMaxH3Client,
    build_h3_worker_nodes,
    probe_h3_cluster,
)
from drama_studio.models import ReferenceShot
from drama_studio.remake_agent import (
    close_orca_agent_session,
    close_orca_agent_terminal,
    get_auto_agent_status,
    inspect_orca_agent_session,
    is_closable_orca_session,
    is_orca_terminal_handle,
    is_orca_worker_dispatch_id,
    is_quota_error_text,
    trigger_orca_agent_for_job,
)
from drama_studio.remake_autofix import (
    check_running_autofix_fast,
    cleanup_finished_autofix_sessions,
    maybe_run_scheduled_autofix,
)
from drama_studio.remake_qa import (
    check_investigating_feedbacks_fast,
    cleanup_finished_qa_sessions,
    dispatch_next_queued_feedback,
)
from drama_studio.remake_store import (
    RemakePlan,
    RemakeShotPlan,
    SubtitleOverlayPlan,
    claim_next_job,
    cleanup_expired_sessions,
    cleanup_old_remake_intermediates,
    count_jobs_in_status,
    ensure_remake_job_dirs,
    fail_stale_analyzing_jobs,
    fail_stale_autofix_runs,
    fail_stale_investigating_feedbacks,
    get_remake_job,
    get_remake_meta,
    has_job_in_status,
    list_finished_jobs_with_open_terminals,
    list_remake_jobs,
    load_remake_plan,
    mark_remake_job_failed,
    normalize_audio_to_wav,
    note_keeps_reference_product,
    recover_interrupted_jobs,
    remake_job_dir,
    set_remake_meta,
    update_remake_job,
)
from drama_studio.storage import probe_media

H3_GRID_FRAMES = (22, 39, 56, 73, 90, 107, 124)
TIKTOK_OPTICAL_VF = (
    "scale=1080:1920:flags=lanczos:force_original_aspect_ratio=increase,"
    "crop=1080:1920,fps=30,setsar=1,"
    "unsharp=5:5:0.55:3:3:0.0,noise=alls=4:allf=t+u,eq=saturation=0.97:contrast=1.01"
)
# 极轻微无感知防音频指纹判重链：轻微高通+三段微调EQ+约+14音分(+0.8%)移调并严格补偿倍速保持原时长
SOURCE_AUDIO_DEDUPE_AF = (
    "highpass=f=35,"
    "equalizer=f=240:t=q:w=1.2:g=0.7,"
    "equalizer=f=3200:t=q:w=1.4:g=-0.6,"
    "asetrate=44100*1.008,aresample=44100,atempo=0.99206349"
)
SOURCE_AUDIO_DEDUPE_NOISE_AMP = 0.0012


def _extract_reference_audio_wav(ref_video: Path, out_wav: Path) -> bool:
    """提取 16kHz 单声道 WAV 供多模态智能体直接听取原片音频特征（产品专属音效/人声解说）。"""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(ref_video),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(out_wav),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 64


def _analyze_reference_audio_shots(
    wav_path: Path | None,
    shot_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """轻量零依赖计算全片与各镜响度/峰值/发声活跃度，帮助智能体快速识别产品专属音效镜头。"""
    if wav_path is None or not wav_path.exists():
        for row in shot_rows:
            row["audio_rms_db"] = None
            row["audio_peak_db"] = None
            row["audio_activity"] = 0.0
            row["audio_hint"] = "无音轨"
        return {"has_audio": False, "rms_db": None, "peak_db": None, "activity": 0.0, "summary": "原视频无音轨"}

    try:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate() or 16000
            raw = wf.readframes(wf.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    except Exception:
        for row in shot_rows:
            row["audio_rms_db"] = None
            row["audio_peak_db"] = None
            row["audio_activity"] = 0.0
            row["audio_hint"] = "音频解析失败"
        return {"has_audio": True, "rms_db": None, "peak_db": None, "activity": 0.0, "summary": "存在音轨（响度解析跳过）"}

    if samples.size == 0:
        for row in shot_rows:
            row["audio_rms_db"] = -90.0
            row["audio_peak_db"] = -90.0
            row["audio_activity"] = 0.0
            row["audio_hint"] = "静音"
        return {"has_audio": True, "rms_db": -90.0, "peak_db": -90.0, "activity": 0.0, "summary": "原视频音轨静音"}

    def _stats(seg: np.ndarray) -> tuple[float, float, float, str]:
        if seg.size == 0:
            return -90.0, -90.0, 0.0, "静音"
        rms = float(np.sqrt(np.mean(seg * seg)))
        peak = float(np.max(np.abs(seg)))
        rms_db = round(20.0 * float(np.log10(max(rms, 1e-6))), 1)
        peak_db = round(20.0 * float(np.log10(max(peak, 1e-6))), 1)
        win = max(1, int(sr * 0.05))
        trimmed = seg[: (seg.size // win) * win]
        if trimmed.size >= win:
            frames = trimmed.reshape(-1, win)
            frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
            activity = round(float(np.mean(frame_rms >= 0.018)), 2)  # >= -35 dBFS
        else:
            activity = 1.0 if rms >= 0.018 else 0.0
        if rms_db < -45.0 and peak_db < -30.0:
            hint = "近乎静音"
        elif rms_db >= -26.0 or peak_db >= -10.0:
            hint = "声音饱满（必听：确认是否含产品专属音效或人声）"
        else:
            hint = "轻度环境音/背景声"
        return rms_db, peak_db, activity, hint

    full_rms, full_peak, full_act, full_hint = _stats(samples)
    for row in shot_rows:
        s_idx = max(0, int(round(float(row["start_sec"]) * sr)))
        e_idx = min(samples.size, max(s_idx + 1, int(round(float(row["end_sec"]) * sr))))
        r_db, p_db, act, hint = _stats(samples[s_idx:e_idx])
        row["audio_rms_db"] = r_db
        row["audio_peak_db"] = p_db
        row["audio_activity"] = act
        row["audio_hint"] = hint

    return {
        "has_audio": True,
        "rms_db": full_rms,
        "peak_db": full_peak,
        "activity": full_act,
        "summary": f"均响 {full_rms:.1f} dBFS · 峰值 {full_peak:.1f} dBFS · 活跃度 {int(full_act * 100)}%（{full_hint}）",
    }


def _choose_h3_grid_frames(duration_sec: float) -> int:
    """将镜头时长对齐到 H3 24fps 的 17k+5 黄金帧数网格（22~124 帧），避免 <1.15s 快切短镜强拉 39 帧造成尾帧停滞重复。"""
    if duration_sec < 1.15:
        return 22
    target_frames = max(39, round(duration_sec * 24.0))
    candidates = [g for g in H3_GRID_FRAMES if g >= 39 and g <= target_frames + 4]
    return max(candidates) if candidates else 39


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
    ref_audio_rel: str = "",
    audio_summary: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """生成给本机 AI Agent 直接接单使用的 analysis_brief.md 与 plan_draft.json。"""
    prod_rel = job["product_image_rel"]
    prod_clean_candidates = list((root / "assets").glob("product_clean.*"))
    default_prod_ref = (
        f"assets/{prod_clean_candidates[0].name}" if prod_clean_candidates else prod_rel
    )
    mode_label = "去重二创版 (remix)" if job["mode"] == "remix" else "纯换品版 (swap)"
    audio_mode = str(job.get("audio_mode") or "auto")
    audio_dedupe = bool(job.get("audio_dedupe", True))
    product_sfx_rel = str(job.get("product_sfx_rel") or "").strip()
    has_product_sfx = bool(product_sfx_rel and (root / product_sfx_rel).exists())
    audio_mode_labels = {
        "auto": "智能保留原声 (auto：听原片自动区分产品专属音效 vs 需替换人声；若绑定了产品专属干声且原片含中文人声，优先使用 product_sfx)",
        "preserve_source": "强制保留原视频原声 (preserve_source：逐镜保留原片产品音效，不叠内置 BGM)",
        "product_sfx": "融入产品专属音效 (product_sfx：剔除原片中文人声，按动作节拍自动融入产品专属干声)",
        "ai_generated": "AI 全新拟音+轻BGM (ai_generated：全片由 H3 重生成拟音并叠轻 BGM)",
    }
    audio_mode_label = audio_mode_labels.get(audio_mode, audio_mode)
    audio_summary_text = (audio_summary or {}).get("summary") or ("存在音轨" if ref_audio_rel else "原视频无音轨")
    keep_ref_product = note_keeps_reference_product(str(job.get("note") or ""))

    lines = [
        f"# 局域网复刻任务拉片简报：{job['title']} (`{job['job_id']}`)",
        "",
        f"- **提单人**：{job['submitter']}",
        f"- **复刻模式**：{mode_label}",
        f"- **音频策略**：{audio_mode_label}",
        f"- **原声防判重微调**：{'开启（保原声同时做无感知声学去重）' if audio_dedupe else '关闭（完全原始波形）'}",
        f"- **绑定产品专属音效干声**：`{root / product_sfx_rel}`（已就绪，可用于 `audio_source: \"product_sfx\"` 零中文穿帮融入）" if has_product_sfx else "- **绑定产品专属音效干声**：无",
        f"- **产品真实尺寸锚点**：{str(job.get('product_size_spec') or '').strip() or '未填（请严格按原片中物体与人手/宠物的真实比例锁死尺寸，严禁跨镜忽大忽小）'}",
        f"- **同事备注**：{job['note'] or '（无额外备注）'}",
    ]
    if keep_ref_product:
        lines.append(
            "- **原片产品保留模式**：已开启（备注明确要求沿用原片产品/不换产品 → 各镜默认设 `reference_images: []` 走 H3 原生 `v2v` 完整保留原片全阶段形态与变形过程，严禁强塞单张静态产品图锁死姿态）"
        )
    lines.extend(
        [
            f"- **参考视频（仅底片元数据，严禁 read_file 读取整条 mp4）**：`{root / job['reference_video_rel']}` ({meta['width']}x{meta['height']} @ {meta['fps']:.1f}fps, {meta['duration_sec']:.2f}s)",
            f"- **参考原声音频（必听）**：`{root / ref_audio_rel}`（{audio_summary_text}）" if ref_audio_rel else f"- **参考原声音频**：无音轨（{audio_summary_text}）",
            f"- **上传产品图**：`{root / prod_rel}`",
            f"- **默认产品纯净图位置**：`{root / default_prod_ref}`（若原图带文字/杂乱背景，请先去字抠底覆盖到此路径）",
            f"- **全片总览拼图**：`{root / contact_sheet_rel}`",
            "",
            "## 已切分并对齐 H3 帧网格的镜头列表",
            "",
        ]
    )
    for row in shot_rows:
        audio_tag = row.get("audio_hint") or "无音轨"
        if row.get("audio_rms_db") is not None:
            audio_tag = f"响度 {row['audio_rms_db']:.1f}dB / 峰值 {row['audio_peak_db']:.1f}dB / 活跃 {int(row['audio_activity'] * 100)}% ({audio_tag})"
        lines.append(
            f"- **{row['shot_id']}** | 原片 `{row['start_sec']:.2f}s ~ {row['end_sec']:.2f}s` ({row['orig_dur']:.2f}s) "
            f"-> 对齐 `{row['total_frames']} 帧` ({row['grid_dur']:.2f}s) | 底片 `{row['source_video']}` | 中帧 `{row['mid_frame']}` | 音频 `{audio_tag}`"
        )

    lines.extend(
        [
            "",
            "## 本机 AI 接单步骤（极速低耗版：严禁翻查源码或读整条 mp4）",
            "",
            f"1. 并行读取 `{root / contact_sheet_rel}` 与产品图 `{root / prod_rel}`（仅对拼图看不清的特写镜最多补看 1~2 张 `frames/S*_mid.jpg`）"
            + (
                f"，并按需读取原片音频 `{root / ref_audio_rel}` 1 次以判断产品专属音效与中文口播；"
                if (ref_audio_rel and audio_mode in ("auto", "product_sfx"))
                else (
                    f"（当前音频模式 `{audio_mode}` 已固定策略，无需读取 `{root / ref_audio_rel}`）；"
                    if ref_audio_rel
                    else "；"
                )
            ),
            f"2. 若产品图干净则直接复用 `{default_prod_ref}`；仅带文字水印或杂乱背景时清洗去字并保存到 `{root / 'assets' / 'product_clean.png'}`；",
            f"3. 参考 `{root / 'plan_draft.json'}` 编写最终 `{root / 'plan.json'}`：",
            "   - 每镜补全 6 段英文 `Ref2VA` 提示词；若为 `remix` 模式可填写 `character_t2i` 让副机自动先出浅灰底宠物/主角定妆照，并在出现主角/宠物的镜头 `reference_images` 中加入 `assets/character_clean.png`；",
            "   - **空镜/产品出画镜**：若原片某镜产品已出画或未出现，必须将该镜 `reference_images` 移除产品图（纯空镜可设 `[]` 自动走 H3 原生 `v2v`），且提示词严禁引用 `<Picture 1>` / `<Subject 1>` 或产品名称；",
            "   - **沿用原片产品、同款多色同框防串色与多形态变形玩具防坍缩铁律**：① 若备注明确要求「沿用参考/原片产品、不换产品」或「仅换鞋子/衣服/字幕，其他保持不变」（又或原片已自带同款产品仅需局部换装/换景），无替换角色镜必须设 `reference_images: []` 走原生 `v2v`（有替换角色镜仅挂 `[\"assets/character_clean.png\"]`），严禁挂靠单张静态产品图锁死原片连续变形或错染同框其他颜色玩具；② 即便需换新产品，若属于变形/折叠双形态玩具且单张 `product_clean` 仅展示完全展开态（如站立机器人、展开六瓣飞碟），对原片处于闭合球壳/收拢初始态的过渡镜，或同框存在红/绿/粉多个同款异色产品且目标色处于折叠球态而另一颜色处于展开飞碟态的镜头，必须移除展开态产品图（设 `[]` 走 `v2v` 或仅挂角色图），防止 H3 按展开形状把参考图颜色错染到另一颜色展开飞碟上造成产品自己换色，闭合镜提示词也严禁提前堆砌尚未露出的机器人头部与四肢词；③ 严格保留 `plan_draft.json` 中 `<1.15s` 快切短镜对齐的 `total_frames: 22`，严禁擅自拉大到 `39` 帧造成画面停滞重复；",
            "   - **小件防放大与模具保真平衡**：所有含产品的镜头在 `subject_definitions` 的 `<Subject 1>` 中必须逐字复用完整的「尺寸锚点 + 模具凹槽/花瓣/纹理/灯环特征」（严禁跨镜删减）；中远景 `detailed_description` 保持远距自然模具质感，严禁写 `clearly visible` 强迫放大画微细节，也严禁写 `purely/strictly as a ... silhouette`、`sphere silhouette` 或 `plain smooth featureless` 等纯轮廓剪影词抹除产品模具结构；",
            "   - **音频保留策略（防产品专属声音丢失）**：",
            "     - 若提单选了 `product_sfx`（且存在 `assets/product_sfx.wav`）：保持 `plan.audio_source = \"product_sfx\"`、`plan.product_sfx_path = \"assets/product_sfx.wav\"`、`plan.audio_dedupe` 按提单设置、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；非产品发声的纯过渡/对话镜头可在单镜设 `audio_source = \"generated\"`；",
            "     - 若提单选了 `preserve_source`：保持 `plan.audio_source = \"source\"`、`plan.audio_dedupe` 按提单设置、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；",
            "     - 若提单选了 `auto`：听完原片音频后逐镜判定——① 若已绑定 `assets/product_sfx.wav` 且原片产品声音里混有中文人声/中式 BGM，**优先用 `audio_source = \"product_sfx\"`**（既保纯正产品发声又 0 中文穿帮）；② 若原片只有纯净产品音效无冲突中文口播，设 `audio_source = \"source\"` 并设 `subtitle.bgm_volume = 0.0`；③ 含需替换中文口播的镜头设 `audio_source = \"generated\"` 并在提示词中写英文替换解说/拟音；",
            "     - 若提单选了 `ai_generated`：保持 `plan.audio_source = \"generated\"`、`subtitle.bgm_volume = 0.16`、`subtitle.native_audio_volume = 1.2`；",
            f"4. 执行提交命令触发副机队列与自动出片：",
            f"   ```bash",
            f"   uv run drama-studio remake-submit-plan {job['job_id']}",
            f"   ```",
        ]
    )

    brief_path = root / "analysis_brief.md"
    brief_path.write_text("\n".join(lines), encoding="utf-8")

    # 按提单音频模式初始化 plan_draft.json 骨架
    if audio_mode == "product_sfx" and has_product_sfx:
        draft_audio_source = "product_sfx"
    elif audio_mode == "preserve_source" and bool(ref_audio_rel):
        draft_audio_source = "source"
    else:
        draft_audio_source = "generated"
    draft_audio_dedupe = audio_dedupe if audio_mode in ("auto", "preserve_source", "product_sfx") else False
    draft_bgm_vol = 0.0 if draft_audio_source in ("source", "product_sfx") else 0.16
    draft_native_vol = 1.0 if draft_audio_source in ("source", "product_sfx") else 1.20
    draft_gen_vol = 0.30 if draft_audio_source == "product_sfx" else 1.0

    draft_shots: list[RemakeShotPlan] = []
    for row in shot_rows:
        if keep_ref_product:
            refs: list[str] = []
        else:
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
                audio_source="inherit",
                source_audio_volume=1.0,
                generated_audio_volume=draft_gen_vol,
                product_sfx_volume=0.90,
                product_sfx_align="energy_gate",
            )
        )

    draft = RemakePlan(
        job_id=job["job_id"],
        mode=job["mode"],
        audio_source=draft_audio_source,  # type: ignore[arg-type]
        audio_dedupe=draft_audio_dedupe,
        product_sfx_path=product_sfx_rel if has_product_sfx else "",
        product_sfx_volume=0.90,
        character_t2i=None,
        shots=draft_shots,
        subtitle=SubtitleOverlayPlan(
            enabled=True,
            hook_text="",
            cta_text="",
            cta_duration_sec=2.0,
            bgm_volume=draft_bgm_vol,
            native_audio_volume=draft_native_vol,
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

    total_scenes = len(scenes)
    done_scenes = 0
    prep_lock = threading.Lock()

    def _prepare_one_scene(item: tuple[int, tuple[float, float]]) -> tuple[ReferenceShot, dict[str, Any]]:
        nonlocal done_scenes
        idx, (start_sec, end_sec) = item
        shot_id = f"S{idx:02d}"
        orig_dur = max(0.3, end_sec - start_sec)
        grid_frames = _choose_h3_grid_frames(orig_dur)
        grid_dur = round(grid_frames / 24.0, 3)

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

        with prep_lock:
            done_scenes += 1
            update_remake_job(
                job_id,
                progress_text=f"本机多核并行切镜对齐中 ({done_scenes}/{total_scenes} 镜)...",
            )

        ref_shot = ReferenceShot(
            index=idx,
            start_sec=start_sec,
            end_sec=end_sec,
            duration_sec=round(orig_dur, 3),
            start_frame=f_start if (root / f_start).exists() else "",
            mid_frame=f_mid if (root / f_mid).exists() else "",
            end_frame=f_end if (root / f_end).exists() else "",
        )
        shot_row = {
            "shot_id": shot_id,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "orig_dur": orig_dur,
            "total_frames": grid_frames,
            "grid_dur": grid_dur,
            "source_video": src_rel,
            "mid_frame": f_mid,
        }
        return ref_shot, shot_row

    indexed_scenes = list(enumerate(scenes, start=1))
    with ThreadPoolExecutor(max_workers=min(4, max(1, total_scenes))) as ex:
        prepared = list(ex.map(_prepare_one_scene, indexed_scenes))

    ref_shots = [r for r, _ in prepared]
    shot_rows = [row for _, row in prepared]

    contact_rel = "contact_sheet.jpg"
    built_sheet = _build_contact_sheet(root, ref_shots, root / contact_rel)
    if not built_sheet:
        contact_rel = ""

    ref_audio_rel = ""
    audio_wav_path: Path | None = None
    if meta.get("has_audio"):
        cand_wav = root / "audio" / "reference_audio.wav"
        if _extract_reference_audio_wav(ref_path, cand_wav):
            ref_audio_rel = "audio/reference_audio.wav"
            audio_wav_path = cand_wav
    audio_summary = _analyze_reference_audio_shots(audio_wav_path, shot_rows)

    brief_rel, _ = _write_analysis_brief(
        root,
        job,
        meta,
        shot_rows,
        contact_rel,
        ref_audio_rel=ref_audio_rel,
        audio_summary=audio_summary,
    )

    return update_remake_job(
        job_id,
        status="waiting_analysis",
        progress_text=f"切镜完成（共 {len(shot_rows)} 镜），等待本机 AI 分析写提示词...",
        error_text="",
        contact_sheet_rel=contact_rel,
        analysis_brief_rel=brief_rel,
        reference_audio_rel=ref_audio_rel,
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


def _build_normalized_audio_chain(
    input_idx: int,
    out_label: str,
    dur: float,
    volume: float,
    *,
    dedupe: bool = False,
    tag: str = "a",
) -> str:
    """将单路输入音轨归一化为 44.1kHz stereo 并精确对齐镜头时长；可选叠加无感知防音频判重微调。"""
    vol = max(0.0, float(volume))
    base = f"[{input_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    if not dedupe:
        return f"{base},apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,volume={vol:.2f}[{out_label}]"

    core_lbl = f"{tag}_core"
    noise_lbl = f"{tag}_noise"
    return (
        f"{base},{SOURCE_AUDIO_DEDUPE_AF},apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[{core_lbl}];"
        f"anoisesrc=color=pink:r=44100:a={SOURCE_AUDIO_DEDUPE_NOISE_AMP}:d={dur:.3f},"
        f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,asetpts=PTS-STARTPTS[{noise_lbl}];"
        f"[{core_lbl}][{noise_lbl}]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"volume={vol:.2f}[{out_label}]"
    )


def _build_beat_synced_product_sfx_wav(
    sfx_wav: Path,
    out_wav: Path,
    target_dur: float,
    source_clip: Path | None,
    shot_index: int,
    align_mode: str = "energy_gate",
) -> Path:
    """将产品专属纯净干声按单镜偏移铺底，并可选跟随原片发声能量包络平滑门控对齐，导出零爆音 44.1kHz stereo WAV。"""
    sr_out = 44100
    target_samples = max(sr_out // 5, int(round(max(0.2, float(target_dur)) * sr_out)))

    # 确保输入音效为标准 44.1kHz stereo 16-bit WAV
    norm_wav = out_wav.with_name(f"_norm_{out_wav.name}")
    read_path = sfx_wav
    try:
        with wave.open(str(sfx_wav), "rb") as wf:
            if wf.getnchannels() != 2 or wf.getframerate() != sr_out or wf.getsampwidth() != 2:
                normalize_audio_to_wav(sfx_wav, norm_wav)
                read_path = norm_wav
    except Exception:
        normalize_audio_to_wav(sfx_wav, norm_wav)
        read_path = norm_wav

    try:
        with wave.open(str(read_path), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
    finally:
        norm_wav.unlink(missing_ok=True)

    stereo = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if stereo.size < 4:
        raise RuntimeError(f"产品专属音效文件为空: {sfx_wav}")
    stereo = stereo.reshape(-1, 2)
    n_src = stereo.shape[0]

    # 按镜头序做错位起始偏移，避免相邻镜头总是从同一毫秒起头产生机械重复感
    offset_samples = int(round(((shot_index * 0.73) % max(0.2, n_src / float(sr_out))) * sr_out)) % n_src
    rolled = np.roll(stereo, -offset_samples, axis=0)

    # 若单条干声短于镜头时长，用 25ms 交叉淡变无缝循环拼接
    if n_src >= target_samples:
        track = rolled[:target_samples].copy()
    else:
        xfade = min(int(sr_out * 0.025), n_src // 4)
        chunks: list[np.ndarray] = [rolled]
        total = n_src
        while total < target_samples + xfade:
            if xfade > 8:
                prev = chunks[-1]
                fade_out = np.linspace(1.0, 0.0, xfade, dtype=np.float32)[:, None]
                fade_in = np.linspace(0.0, 1.0, xfade, dtype=np.float32)[:, None]
                prev[-xfade:] = prev[-xfade:] * fade_out + rolled[:xfade] * fade_in
                chunks.append(rolled[xfade:])
                total += n_src - xfade
            else:
                chunks.append(rolled)
                total += n_src
        track = np.concatenate(chunks, axis=0)[:target_samples].copy()

    # 若启用 energy_gate 且原镜有音轨，则跟踪原片高能量动作发声区间做平滑包络门控
    if align_mode == "energy_gate" and source_clip is not None and source_clip.exists():
        tmp_src_wav = out_wav.with_name(f"_gate_{out_wav.name}")
        try:
            if _extract_reference_audio_wav(source_clip, tmp_src_wav):
                with wave.open(str(tmp_src_wav), "rb") as swf:
                    sr_in = swf.getframerate() or 16000
                    sraw = swf.readframes(swf.getnframes())
                smono = np.frombuffer(sraw, dtype=np.int16).astype(np.float32) / 32768.0
                win = max(1, int(sr_in * 0.025))  # 25ms 帧
                n_frames = smono.size // win
                if n_frames >= 8:
                    frames = smono[: n_frames * win].reshape(n_frames, win)
                    rms = np.sqrt(np.mean(frames * frames, axis=1))
                    p90 = float(np.percentile(rms, 90))
                    p25 = float(np.percentile(rms, 25))
                    # 仅当原镜存在明显“爆发发声 vs 静音/弱停顿”起伏时才门控；持续满节奏出拳则全程保持 1.0
                    if p90 >= 0.03 and p90 > p25 * 1.55:
                        thr = max(0.025, p25 + 0.32 * (p90 - p25))
                        mask = rms >= thr
                        # 前后各扩 2 帧（±50ms）保护起音与尾音
                        padded = mask.copy()
                        for shift in (-2, -1, 1, 2):
                            shifted = np.roll(mask, shift)
                            if shift > 0:
                                shifted[:shift] = False
                            else:
                                shifted[shift:] = False
                            padded |= shifted
                        # 闭合 <= 6 帧（150ms）的极短间隙，保持连招流畅
                        closed = padded.copy()
                        idx_true = np.flatnonzero(padded)
                        if idx_true.size >= 2:
                            for k in range(idx_true.size - 1):
                                if idx_true[k + 1] - idx_true[k] <= 7:
                                    closed[idx_true[k] : idx_true[k + 1] + 1] = True
                        act_ratio = float(np.mean(closed))
                        if 0.12 <= act_ratio <= 0.92:
                            env_frames = np.where(closed, 1.0, 0.04).astype(np.float32)
                            x_src = np.linspace(0.0, 1.0, n_frames, dtype=np.float32)
                            x_dst = np.linspace(0.0, 1.0, target_samples, dtype=np.float32)
                            env = np.interp(x_dst, x_src, env_frames).astype(np.float32)
                            # 45ms 平滑窗口消除门控切换突刺
                            klen = max(3, int(sr_out * 0.045))
                            kernel = np.ones(klen, dtype=np.float32) / float(klen)
                            env = np.convolve(env, kernel, mode="same")
                            track *= env[:, None]
        finally:
            tmp_src_wav.unlink(missing_ok=True)

    # 首尾柔和淡入淡出（20ms / 30ms），彻底杜绝镜头拼接爆音
    fi = min(int(sr_out * 0.02), target_samples // 4)
    fo = min(int(sr_out * 0.03), target_samples // 4)
    if fi > 4:
        track[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    if fo > 4:
        track[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]

    pcm16 = np.clip(track * 32767.0, -32768.0, 32767.0).astype(np.int16)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as owf:
        owf.setnchannels(2)
        owf.setsampwidth(2)
        owf.setframerate(sr_out)
        owf.writeframes(pcm16.tobytes())
    return out_wav


def composite_remake_masters(job_id: str, plan: RemakePlan) -> tuple[str, str]:
    """第 4 阶段：FFmpeg iPhone 光学精修 + 逐镜原声/产品专属干声/AI拟音路由（支持无感知声学去重）与 BGM 混音，导出双母版。"""
    root = remake_job_dir(job_id)
    out_dir = root / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    enabled_shots = [s for s in plan.shots if s.enabled]
    shot_items: list[tuple[RemakeShotPlan, Path]] = []
    for shot in enabled_shots:
        p = root / "generated_shots" / f"{shot.shot_id}.mp4"
        if not p.exists():
            raise FileNotFoundError(f"缺少已生成的镜头文件: {p}")
        shot_items.append((shot, p))

    # 解析产品专属干声路径（若存在）
    resolved_product_sfx: Path | None = None
    sfx_rel_cand = (plan.product_sfx_path or "").strip() or "assets/product_sfx.wav"
    sfx_cand_path = (root / sfx_rel_cand).resolve()
    if root.resolve() in sfx_cand_path.parents and sfx_cand_path.is_file():
        resolved_product_sfx = sfx_cand_path

    # 先拼接每个镜头（按每镜 audio_source 路由 generated / source / mix / product_sfx，并兜底静音轨确保 concat 永不报错）
    cmd: list[str] = ["ffmpeg", "-y", "-v", "error"]
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    temp_sfx_files: list[Path] = []
    total_est_dur = 0.0
    input_idx = 0

    for idx, (shot, gen_clip) in enumerate(shot_items):
        gen_info = probe_media(gen_clip)
        gen_dur = max(0.3, float(gen_info["duration_sec"] or 2.0))
        src_clip = (root / shot.source_video).resolve()
        src_info: dict[str, Any] | None = None
        if src_clip.exists():
            try:
                src_info = probe_media(src_clip)
            except Exception:
                src_info = None
        src_dur = float((src_info or {}).get("duration_sec") or 0.0)
        need_trim_tail = bool(src_info and src_dur >= 0.35 and (gen_dur - src_dur) > 0.06)
        dur = round(src_dur, 3) if need_trim_tail else gen_dur
        total_est_dur += dur

        gen_in = input_idx
        cmd.extend(["-i", str(gen_clip)])
        input_idx += 1
        if need_trim_tail:
            filter_parts.append(f"[{gen_in}:v]trim=0:{dur:.3f},setpts=PTS-STARTPTS,{TIKTOK_OPTICAL_VF}[v{idx}]")
        else:
            filter_parts.append(f"[{gen_in}:v]{TIKTOK_OPTICAL_VF}[v{idx}]")

        eff_source = plan.audio_source if shot.audio_source == "inherit" else shot.audio_source
        src_in: int | None = None
        src_has_audio = False
        if eff_source in ("source", "mix") and src_info and src_info.get("has_audio"):
            src_in = input_idx
            cmd.extend(["-i", str(src_clip)])
            input_idx += 1
            src_has_audio = True

        gen_has_audio = bool(gen_info.get("has_audio"))
        use_dedupe = bool(plan.audio_dedupe)

        if eff_source == "product_sfx" and resolved_product_sfx is not None:
            shot_sfx_wav = out_dir / f"_sfx_{shot.shot_id}.wav"
            _build_beat_synced_product_sfx_wav(
                sfx_wav=resolved_product_sfx,
                out_wav=shot_sfx_wav,
                target_dur=dur,
                source_clip=src_clip if src_clip.exists() else None,
                shot_index=idx,
                align_mode=shot.product_sfx_align,
            )
            temp_sfx_files.append(shot_sfx_wav)
            sfx_in = input_idx
            cmd.extend(["-i", str(shot_sfx_wav)])
            input_idx += 1
            sfx_vol = max(0.0, float(shot.product_sfx_volume if shot.product_sfx_volume is not None else plan.product_sfx_volume))
            # 当单镜未显式调低 generated_audio_volume（仍为默认 1.0）时，自动压低 H3 底噪到 0.30 让产品专属干声清晰突出
            bed_vol = 0.30 if abs(float(shot.generated_audio_volume) - 1.0) < 1e-6 else max(0.0, float(shot.generated_audio_volume))
            if gen_has_audio and bed_vol > 0.0:
                filter_parts.append(
                    _build_normalized_audio_chain(
                        sfx_in,
                        f"asfx{idx}",
                        dur,
                        sfx_vol,
                        dedupe=use_dedupe,
                        tag=f"sfx{idx}",
                    )
                )
                filter_parts.append(
                    _build_normalized_audio_chain(
                        gen_in,
                        f"abed{idx}",
                        dur,
                        bed_vol,
                        dedupe=False,
                        tag=f"bed{idx}",
                    )
                )
                filter_parts.append(
                    f"[asfx{idx}][abed{idx}]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a{idx}]"
                )
            else:
                filter_parts.append(
                    _build_normalized_audio_chain(
                        sfx_in,
                        f"a{idx}",
                        dur,
                        sfx_vol,
                        dedupe=use_dedupe,
                        tag=f"sfx{idx}",
                    )
                )
        elif eff_source == "source" and src_in is not None and src_has_audio:
            filter_parts.append(
                _build_normalized_audio_chain(
                    src_in,
                    f"a{idx}",
                    dur,
                    shot.source_audio_volume,
                    dedupe=use_dedupe,
                    tag=f"src{idx}",
                )
            )
        elif eff_source == "mix" and src_in is not None and src_has_audio and gen_has_audio:
            filter_parts.append(
                _build_normalized_audio_chain(
                    src_in,
                    f"asrc{idx}",
                    dur,
                    shot.source_audio_volume,
                    dedupe=use_dedupe,
                    tag=f"src{idx}",
                )
            )
            filter_parts.append(
                _build_normalized_audio_chain(
                    gen_in,
                    f"agen{idx}",
                    dur,
                    shot.generated_audio_volume,
                    dedupe=False,
                    tag=f"gen{idx}",
                )
            )
            filter_parts.append(
                f"[asrc{idx}][agen{idx}]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a{idx}]"
            )
        elif eff_source == "mix" and src_in is not None and src_has_audio:
            filter_parts.append(
                _build_normalized_audio_chain(
                    src_in,
                    f"a{idx}",
                    dur,
                    shot.source_audio_volume,
                    dedupe=use_dedupe,
                    tag=f"src{idx}",
                )
            )
        elif gen_has_audio:
            filter_parts.append(
                _build_normalized_audio_chain(
                    gen_in,
                    f"a{idx}",
                    dur,
                    shot.generated_audio_volume,
                    dedupe=False,
                    tag=f"gen{idx}",
                )
            )
        else:
            filter_parts.append(
                f"anullsrc=r=44100:cl=stereo,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[a{idx}]"
            )

        concat_inputs.append(f"[v{idx}][a{idx}]")

    n = len(shot_items)
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[vout][anative]")

    bgm_path = _resolve_bgm_path(plan.subtitle.bgm_path)
    native_vol = max(0.0, float(plan.subtitle.native_audio_volume))
    bgm_vol = max(0.0, float(plan.subtitle.bgm_volume))

    if bgm_path is not None and bgm_vol > 0.0:
        bgm_idx = input_idx
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        input_idx += 1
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
            "fast",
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
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    finally:
        for tf in temp_sfx_files:
            tf.unlink(missing_ok=True)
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
            "fast",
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


def _compact_progress_detail(msg: str) -> str:
    """将轮询长文案提炼成适合多卡并发状态栏展示的短标签（如 渲染中 45s / 下载中）。"""
    m = re.search(r"已耗时\s*(\d+s)", msg)
    if m:
        return f"渲染中 {m.group(1)}"
    if "下载" in msg:
        return "下载中"
    if "提交" in msg:
        return "提交中"
    if "已接单" in msg:
        return "已接单"
    return msg[:22]


def _select_active_h3_nodes(
    h3_client: MiniMaxH3Client | None = None,
    h3_nodes: list[H3WorkerNode] | None = None,
    *,
    return_standby: bool = False,
) -> list[H3WorkerNode] | tuple[list[H3WorkerNode], list[H3WorkerNode]]:
    """筛选可用于本次并发渲染的在线 H3 算力节点（单机/多机统一抽象，可选返回离线待热重连节点）。"""
    if h3_client is not None:
        if not h3_client.is_configured():
            raise RuntimeError("尚未配置副机 H3_API_KEY，请在 .env 中填入密钥后重试。")
        one = [H3WorkerNode(node_id="node_1", name="算力节点1", client=h3_client)]
        return (one, []) if return_standby else one

    pool = h3_nodes if h3_nodes is not None else build_h3_worker_nodes()
    configured_pool = [n for n in pool if n.client.is_configured()]
    if not configured_pool:
        raise RuntimeError("尚未配置 H3 算力节点与密钥，请在 .env 中配置 H3_WORKERS 或 H3_API_KEY。")

    if len(configured_pool) == 1:
        return (configured_pool, []) if return_standby else configured_pool

    cluster = probe_h3_cluster(configured_pool)
    status_by_id = {item["node_id"]: item for item in cluster.get("nodes", [])}
    online_nodes = [
        n
        for n in configured_pool
        if status_by_id.get(n.node_id, {}).get("online")
        and status_by_id.get(n.node_id, {}).get("auth_ok")
    ]
    standby_nodes = [n for n in configured_pool if n not in online_nodes]
    if not online_nodes:
        err_bits = [
            f"{item['name']}: {item.get('error') or '离线'}"
            for item in cluster.get("nodes", [])
        ]
        raise RuntimeError(f"当前所有 H3 算力节点均不可用（{'; '.join(err_bits)}）")

    online_nodes.sort(
        key=lambda n: (
            status_by_id.get(n.node_id, {}).get("queue_running", 0)
            + status_by_id.get(n.node_id, {}).get("queue_pending", 0),
            status_by_id.get(n.node_id, {}).get("latency_ms", 0),
        )
    )
    return (online_nodes, standby_nodes) if return_standby else online_nodes


@dataclass
class _ActiveRenderJob:
    """多卡跨任务流水线调度中的单条渲染任务状态。"""

    job_id: str
    rank: int
    root: Path
    plan: RemakePlan
    enabled_shots: list[RemakeShotPlan]
    shot_states: dict[str, dict[str, Any]]
    pending_t2i: bool = False
    t2i_output_path: Path | None = None
    t2i_in_flight: bool = False
    t2i_failed_nodes: set[str] = field(default_factory=set)
    pending_shots: list[tuple[RemakeShotPlan, set[str]]] = field(default_factory=list)
    in_flight_shots: int = 0
    failed: bool = False
    error_msgs: list[str] = field(default_factory=list)
    compositing_started: bool = False
    last_flush_ts: float = 0.0


def run_remake_render_pipeline(
    initial_job_id: str,
    *,
    claim_next_fn: Callable[[], dict[str, Any] | None] | None = None,
    h3_client: MiniMaxH3Client | None = None,
    h3_nodes: list[H3WorkerNode] | None = None,
    stop_event: threading.Event | None = None,
    rejoin_probe_interval_sec: float = 30.0,
) -> dict[str, dict[str, Any]]:
    """第 3~4 阶段全局多卡流水线调度器：
    - 单任务内按 LPT（最长帧数优先）双卡并发生成；
    - 跨任务「尾隙预取」：当队首任务进入尾镜或 FFmpeg 合成时，空闲 RTX 5080 立即预取下一条 queued_render，实现 0 空卡；
    - 离线节点热重连：批次运行中定期探测原离线算力节点，一旦恢复在线立即动态热加入当前并发池；
    - 独立 CPU 合成线程：FFmpeg 光学精修与双母版压制不阻塞 GPU 槽位；
    - 单卡严格 1 并发槽、单节点故障自动转移、已完成镜头永久断点复用。
    """
    selected = _select_active_h3_nodes(
        h3_client=h3_client,
        h3_nodes=h3_nodes,
        return_standby=True,
    )
    active_nodes, standby_nodes = selected  # type: ignore[misc]
    all_nodes_by_id: dict[str, H3WorkerNode] = {
        n.node_id: n for n in [*active_nodes, *standby_nodes]
    }
    node_count = len(active_nodes)

    state_lock = threading.Lock()
    work_cond = threading.Condition(state_lock)
    claim_lock = threading.Lock()
    active_jobs: dict[str, _ActiveRenderJob] = {}
    results_map: dict[str, dict[str, Any]] = {}
    next_rank = [0]
    prefetch_in_flight = [0]
    alive_node_ids: set[str] = {n.node_id for n in active_nodes}
    # 离线或中途连续异常被临时隔离的算力节点 -> (node, next_probe_monotonic_ts)，恢复在线后自动热重连
    standby_map: dict[str, tuple[H3WorkerNode, float]] = {
        n.node_id: (n, 0.0) for n in standby_nodes
    }
    composite_threads: list[threading.Thread] = []

    def _current_mode_tag() -> str:
        alive_n = len(alive_node_ids)
        if alive_n > 1:
            return f"{alive_n}机并发"
        if alive_n == 1:
            only_id = next(iter(alive_node_ids))
            only_name = all_nodes_by_id[only_id].name if only_id in all_nodes_by_id else "单节点"
            if standby_map:
                return f"{only_name}(另{len(standby_map)}台探测恢复中)"
            return only_name
        return f"{node_count}机并发" if node_count > 1 else active_nodes[0].name

    def _build_progress_summary(aj: _ActiveRenderJob) -> str:
        total = len(aj.enabled_shots)
        done_n = sum(1 for v in aj.shot_states.values() if v["status"] == "done")
        cur_tag = _current_mode_tag()
        if aj.t2i_in_flight:
            return f"{cur_tag}生成 ({done_n}/{total} 镜) · 正在生成去重主角定妆照 (t2i)..."
        running_parts: list[str] = []
        for s in aj.enabled_shots:
            st = aj.shot_states[s.shot_id]
            if st["status"] == "running":
                detail = f"({st['detail']})" if st.get("detail") else ""
                node_lbl = st.get("node") or "算力机"
                running_parts.append(f"{node_lbl}: {s.shot_id}{detail}")
        if running_parts:
            tag = f"{len(running_parts)}机并发" if len(running_parts) > 1 else cur_tag
            return f"{tag}生成 ({done_n}/{total} 镜) · " + " | ".join(running_parts)
        return f"{cur_tag}生成 ({done_n}/{total} 镜)..."

    def _flush_job(aj: _ActiveRenderJob, force: bool = False, custom_text: str | None = None) -> None:
        now = time.monotonic()
        if not force and (now - aj.last_flush_ts) < 1.2:
            return
        aj.last_flush_ts = now
        done_n = sum(1 for v in aj.shot_states.values() if v["status"] == "done")
        update_remake_job(
            aj.job_id,
            status="generating",
            shots_total=len(aj.enabled_shots),
            shots_done=done_n,
            shot_states_json=json.dumps(aj.shot_states, ensure_ascii=False),
            progress_text=custom_text if custom_text is not None else _build_progress_summary(aj),
        )

    def _mark_job_failed(aj: _ActiveRenderJob, err_msg: str) -> None:
        aj.failed = True
        aj.error_msgs.append(err_msg)
        full_err = "；".join(aj.error_msgs)
        results_map[aj.job_id] = update_remake_job(
            aj.job_id,
            status="failed",
            shots_done=sum(1 for v in aj.shot_states.values() if v["status"] == "done"),
            shot_states_json=json.dumps(aj.shot_states, ensure_ascii=False),
            progress_text="算力生成或合成失败（可点重试断点续跑）",
            error_text=full_err,
        )

    def _start_composite_if_ready(aj: _ActiveRenderJob) -> None:
        if (
            aj.failed
            or aj.compositing_started
            or aj.pending_t2i
            or aj.t2i_in_flight
            or aj.pending_shots
            or aj.in_flight_shots > 0
        ):
            return
        aj.compositing_started = True
        total = len(aj.enabled_shots)
        update_remake_job(
            aj.job_id,
            status="compositing",
            shots_done=total,
            shot_states_json=json.dumps(aj.shot_states, ensure_ascii=False),
            progress_text="FFmpeg 正在执行 iPhone 光学精修与双母版合成...",
        )

        def _do_composite(target_aj: _ActiveRenderJob) -> None:
            try:
                clean_rel, subtitled_rel = composite_remake_masters(target_aj.job_id, target_aj.plan)
                done_row = update_remake_job(
                    target_aj.job_id,
                    status="done",
                    shots_done=len(target_aj.enabled_shots),
                    shot_states_json=json.dumps(target_aj.shot_states, ensure_ascii=False),
                    output_clean_rel=clean_rel,
                    output_subtitled_rel=subtitled_rel,
                    progress_text=f"全部完成（共 {len(target_aj.enabled_shots)} 镜），可直接在线预览与下载成片！",
                    error_text="",
                )
                if done_row.get("auto_dubbing"):
                    try:
                        from drama_studio.dubbing import ensure_linked_dubbing_for_remake_job

                        linked_dub = ensure_linked_dubbing_for_remake_job(target_aj.job_id)
                        if linked_dub is not None:
                            done_row = get_remake_job(target_aj.job_id)
                    except Exception as dub_exc:
                        print(f"[remake-worker] 联动创建配音工作台草稿异常 ({target_aj.job_id}): {dub_exc}", flush=True)
                with work_cond:
                    results_map[target_aj.job_id] = done_row
                    work_cond.notify_all()
            except Exception as exc:
                with work_cond:
                    _mark_job_failed(target_aj, f"FFmpeg 合成失败: {exc}")
                    work_cond.notify_all()

        ct = threading.Thread(
            target=_do_composite,
            args=(aj,),
            name=f"remake-comp-{aj.job_id[-6:]}",
            daemon=True,
        )
        ct.start()
        composite_threads.append(ct)

    def _prepare_job(jid: str) -> _ActiveRenderJob:
        root = remake_job_dir(jid)
        plan = load_remake_plan(jid)
        enabled_shots = [s for s in plan.shots if s.enabled]
        shot_states: dict[str, dict[str, Any]] = {
            s.shot_id: {"status": "pending", "node": "", "detail": ""}
            for s in enabled_shots
        }

        pending_t2i = False
        t2i_out: Path | None = None
        if plan.character_t2i is not None:
            char_out = (root / plan.character_t2i.output_path).resolve()
            if root.resolve() not in char_out.parents:
                raise ValueError(f"非法 character_t2i 输出路径: {plan.character_t2i.output_path}")
            if not (char_out.exists() and char_out.stat().st_size > 0):
                pending_t2i = True
                t2i_out = char_out

        pending_shots: list[tuple[RemakeShotPlan, set[str]]] = []
        for shot in enabled_shots:
            out_mp4 = root / "generated_shots" / f"{shot.shot_id}.mp4"
            if out_mp4.exists() and out_mp4.stat().st_size > 1024:
                shot_states[shot.shot_id] = {"status": "done", "node": "断点复用", "detail": ""}
            else:
                src_mp4 = (root / shot.source_video).resolve()
                if not src_mp4.exists():
                    raise FileNotFoundError(f"镜头 {shot.shot_id} 缺少源视频: {src_mp4}")
                for rel in shot.reference_images:
                    rp = (root / rel).resolve()
                    if t2i_out is not None and rp == t2i_out:
                        continue
                    if not rp.exists():
                        raise FileNotFoundError(f"镜头 {shot.shot_id} 缺少参考图: {rp}")
                pending_shots.append((shot, set()))

        # LPT（最长帧数优先）排序：先让多张显卡并行吃下最重的大帧数镜头，小镜自动填缝
        pending_shots.sort(key=lambda item: (-int(item[0].total_frames), item[0].shot_id))

        aj = _ActiveRenderJob(
            job_id=jid,
            rank=next_rank[0],
            root=root,
            plan=plan,
            enabled_shots=enabled_shots,
            shot_states=shot_states,
            pending_t2i=pending_t2i,
            t2i_output_path=t2i_out,
            pending_shots=pending_shots,
        )
        next_rank[0] += 1
        _flush_job(
            aj,
            force=True,
            custom_text=(
                f"已接入 {node_count} 台算力节点（{' / '.join(n.name for n in active_nodes)}），"
                f"准备生成共 {len(enabled_shots)} 镜..."
            ),
        )
        return aj

    # 初始化首条任务
    first_aj = _prepare_job(initial_job_id)
    with work_cond:
        active_jobs[initial_job_id] = first_aj
        _start_composite_if_ready(first_aj)

    def _ordered_gpu_jobs() -> list[_ActiveRenderJob]:
        return sorted(
            (j for j in active_jobs.values() if not j.failed and not j.compositing_started),
            key=lambda j: j.rank,
        )

    def _total_gpu_in_flight() -> int:
        return sum(
            (1 if j.t2i_in_flight else 0) + j.in_flight_shots
            for j in active_jobs.values()
            if not j.failed and not j.compositing_started
        )

    def _quarantine_node_locked(node: H3WorkerNode, reason: str) -> None:
        """将连续异常的算力节点临时移出并发池并加入冷却探活表，恢复在线后由 _rejoin_monitor 自动热重连。"""
        alive_node_ids.discard(node.node_id)
        if rejoin_probe_interval_sec > 0:
            cooldown = max(0.05, float(rejoin_probe_interval_sec))
            standby_map[node.node_id] = (node, time.monotonic() + cooldown)
        print(
            f"[remake-worker] {node.name} ({node.node_id}) 连续异常，临时隔离等待恢复探活: {reason}",
            flush=True,
        )

    def _try_prefetch_next_job() -> Literal["fetched", "busy", "empty"]:
        """跨任务尾隙预取：当活跃 GPU 任务数少于在线显卡数时，提前认领下一条 queued_render。
        返回 "busy" 表示另一张卡正在预取准备任务，调用方必须等待而非误判队列为空直接退出。
        """
        if claim_next_fn is None:
            return "empty"
        if stop_event is not None and stop_event.is_set():
            return "empty"
        if not claim_lock.acquire(blocking=False):
            return "busy"
        with work_cond:
            prefetch_in_flight[0] += 1
        try:
            with work_cond:
                gpu_jobs_count = len(_ordered_gpu_jobs())
                max_concurrent_jobs = max(1, len(alive_node_ids))
                if gpu_jobs_count >= max_concurrent_jobs:
                    return "empty"
            claimed = claim_next_fn()
            if claimed is None:
                return "empty"
            jid = claimed["job_id"]
            try:
                new_aj = _prepare_job(jid)
            except Exception as exc:
                results_map[jid] = update_remake_job(
                    jid,
                    status="failed",
                    progress_text="预取任务初始化失败（可检查素材后重试）",
                    error_text=str(exc),
                )
                return "fetched"
            with work_cond:
                active_jobs[jid] = new_aj
                _start_composite_if_ready(new_aj)
                work_cond.notify_all()
            return "fetched"
        finally:
            with work_cond:
                prefetch_in_flight[0] = max(0, prefetch_in_flight[0] - 1)
                work_cond.notify_all()
            claim_lock.release()

    def _node_worker(node: H3WorkerNode) -> None:
        consecutive_failures = 0
        try:
            while True:
                unit: tuple[Any, ...] | None = None
                need_prefetch = False
                with work_cond:
                    while True:
                        if node.node_id not in alive_node_ids:
                            return

                        # 按 FIFO 优先级扫描活跃任务，队首任务始终优先拿卡，尾隙再让位给预取任务
                        gpu_jobs = _ordered_gpu_jobs()
                        for aj in gpu_jobs:
                            if (
                                aj.pending_t2i
                                and not aj.t2i_in_flight
                                and node.node_id not in aj.t2i_failed_nodes
                            ):
                                aj.t2i_in_flight = True
                                unit = ("t2i", aj)
                                break
                            if not aj.pending_t2i and aj.pending_shots:
                                pick_idx = next(
                                    (
                                        idx
                                        for idx, (_, failed_set) in enumerate(aj.pending_shots)
                                        if node.node_id not in failed_set
                                    ),
                                    None,
                                )
                                if pick_idx is not None:
                                    shot, failed_set = aj.pending_shots.pop(pick_idx)
                                    aj.in_flight_shots += 1
                                    unit = ("rv2v", aj, shot, failed_set)
                                    break

                        if unit is not None:
                            break

                        # 检查是否存在已无任何存活节点可接手的任务 -> 立刻标失败
                        marked_any = False
                        for aj in gpu_jobs:
                            if aj.pending_t2i and not aj.t2i_in_flight and not (alive_node_ids - aj.t2i_failed_nodes):
                                _mark_job_failed(aj, "所有在线节点生成去重主角定妆照 (t2i) 均失败")
                                marked_any = True
                            elif not aj.pending_t2i and aj.pending_shots:
                                stuck = [
                                    s for s, fset in aj.pending_shots if not (alive_node_ids - fset)
                                ]
                                if stuck:
                                    for bad_s in stuck:
                                        aj.shot_states[bad_s.shot_id] = {
                                            "status": "failed",
                                            "node": node.name,
                                            "detail": "所有节点均失败",
                                        }
                                    _mark_job_failed(
                                        aj,
                                        f"镜头 {', '.join(s.shot_id for s in stuck)} 在全部可用算力节点上均生成失败",
                                    )
                                    marked_any = True
                        if marked_any:
                            work_cond.notify_all()
                            continue

                        # 当前无本地可领镜头，若允许跨单尾隙预取且活跃任务数 < 在线卡数，尝试预取下一单
                        if claim_next_fn is not None and len(gpu_jobs) < max(1, len(alive_node_ids)):
                            need_prefetch = True
                            break

                        # 没有任何进行中的 GPU 任务且没有其他线程正在预取 -> 全部结束，安全退出
                        if _total_gpu_in_flight() == 0 and not gpu_jobs and prefetch_in_flight[0] == 0:
                            return

                        # 仍有其他节点在跑或正在预取（可能解锁新分镜/故障回流）-> 短暂等待
                        work_cond.wait(timeout=0.25)

                if need_prefetch:
                    fetch_res = _try_prefetch_next_job()
                    if fetch_res == "fetched":
                        continue
                    with work_cond:
                        if fetch_res == "busy" or prefetch_in_flight[0] > 0:
                            work_cond.wait(timeout=0.15)
                            continue
                        # 队列里确实没有下一单可预取：仅当全局已无在跑任务且无并发预取时才退出
                        if _total_gpu_in_flight() == 0 and not _ordered_gpu_jobs() and prefetch_in_flight[0] == 0:
                            return
                        work_cond.wait(timeout=0.3)
                    continue

                if unit is None:
                    return

                kind = unit[0]
                if kind == "t2i":
                    aj = unit[1]
                    assert aj.plan.character_t2i is not None and aj.t2i_output_path is not None
                    with work_cond:
                        _flush_job(
                            aj,
                            force=True,
                            custom_text=f"{node.name} 正在生成去重主角定妆照 (t2i)...",
                        )
                    try:
                        node.client.generate_t2i(
                            prompt=aj.plan.character_t2i.prompt,
                            output_path=aj.t2i_output_path,
                            width=aj.plan.character_t2i.width,
                            height=aj.plan.character_t2i.height,
                            steps=aj.plan.character_t2i.steps,
                            cfg=aj.plan.character_t2i.cfg,
                            seed=aj.plan.character_t2i.seed,
                            on_progress=lambda msg, a=aj, nm=node.name: _flush_job(
                                a,
                                force=False,
                                custom_text=f"{nm} 生成定妆照 (t2i) · {msg}",
                            ),
                        )
                        consecutive_failures = 0
                        with work_cond:
                            aj.t2i_in_flight = False
                            aj.pending_t2i = False
                            _flush_job(aj, force=True)
                            _start_composite_if_ready(aj)
                            work_cond.notify_all()
                    except Exception as exc:
                        consecutive_failures += 1
                        with work_cond:
                            aj.t2i_in_flight = False
                            aj.t2i_failed_nodes.add(node.node_id)
                            if consecutive_failures >= 2 and len(alive_node_ids) > 1:
                                _quarantine_node_locked(node, f"t2i 连续失败: {exc}")
                            if not (alive_node_ids - aj.t2i_failed_nodes):
                                _mark_job_failed(aj, f"定妆照 (t2i) 生成失败 ({node.name}): {exc}")
                            work_cond.notify_all()
                    continue

                # kind == "rv2v"
                aj, shot, failed_nodes = unit[1], unit[2], unit[3]
                out_mp4 = aj.root / "generated_shots" / f"{shot.shot_id}.mp4"
                src_mp4 = (aj.root / shot.source_video).resolve()
                ref_imgs = [(aj.root / rel).resolve() for rel in shot.reference_images]

                with work_cond:
                    aj.shot_states[shot.shot_id] = {
                        "status": "running",
                        "node": node.name,
                        "detail": "提交中",
                    }
                    _flush_job(aj, force=True)

                def _on_prog(msg: str, a: _ActiveRenderJob = aj, sid: str = shot.shot_id, nm: str = node.name) -> None:
                    with work_cond:
                        if a.shot_states.get(sid, {}).get("status") == "running":
                            a.shot_states[sid] = {
                                "status": "running",
                                "node": nm,
                                "detail": _compact_progress_detail(msg),
                            }
                            _flush_job(a, force=False)

                try:
                    node.client.generate_rv2v(
                        source_video=src_mp4,
                        reference_images=ref_imgs,
                        prompt=shot.prompt,
                        output_path=out_mp4,
                        width=shot.width,
                        height=shot.height,
                        total_frames=shot.total_frames,
                        steps=shot.steps,
                        seed=shot.seed,
                        wait_step_sec=30,
                        on_progress=_on_prog,
                    )
                    consecutive_failures = 0
                    with work_cond:
                        aj.in_flight_shots -= 1
                        aj.shot_states[shot.shot_id] = {
                            "status": "done",
                            "node": node.name,
                            "detail": "",
                        }
                        _flush_job(aj, force=True)
                        _start_composite_if_ready(aj)
                        work_cond.notify_all()
                except Exception as exc:
                    consecutive_failures += 1
                    new_failed = set(failed_nodes) | {node.node_id}
                    with work_cond:
                        aj.in_flight_shots -= 1
                        if consecutive_failures >= 2 and len(alive_node_ids) > 1:
                            _quarantine_node_locked(node, f"{shot.shot_id} 连续失败: {exc}")
                        other_alive = alive_node_ids - new_failed
                        if other_alive and not aj.failed:
                            aj.shot_states[shot.shot_id] = {
                                "status": "pending",
                                "node": "",
                                "detail": f"{node.name}异常，转交备用节点",
                            }
                            aj.pending_shots.append((shot, new_failed))
                            aj.pending_shots.sort(
                                key=lambda item: (-int(item[0].total_frames), item[0].shot_id)
                            )
                            _flush_job(aj, force=True)
                        else:
                            aj.shot_states[shot.shot_id] = {
                                "status": "failed",
                                "node": node.name,
                                "detail": str(exc)[:60],
                            }
                            _mark_job_failed(aj, f"{shot.shot_id} ({node.name}): {exc}")
                        work_cond.notify_all()
        finally:
            with work_cond:
                alive_node_ids.discard(node.node_id)
                work_cond.notify_all()

    worker_threads: list[threading.Thread] = []
    threads_lock = threading.Lock()
    pipeline_done_event = threading.Event()
    rejoin_thread: threading.Thread | None = None

    def _spawn_node_worker(node: H3WorkerNode) -> None:
        t = threading.Thread(
            target=_node_worker,
            args=(node,),
            name=f"h3-slot-{node.node_id}",
            daemon=True,
        )
        with threads_lock:
            worker_threads.append(t)
        t.start()

    if _ordered_gpu_jobs():
        for node in active_nodes:
            _spawn_node_worker(node)

        # 只要集群配置了多台显卡节点，就常驻后台热重连探活线程：
        # 无论是初始离线节点，还是运行中途因偶发故障被临时隔离的节点，恢复在线后一律自动热加入双机并发
        if len(all_nodes_by_id) > 1 and rejoin_probe_interval_sec > 0:
            tick_sec = max(0.05, min(float(rejoin_probe_interval_sec), 5.0))

            def _rejoin_monitor() -> None:
                while not pipeline_done_event.is_set():
                    if stop_event is not None and stop_event.is_set():
                        return
                    if pipeline_done_event.wait(timeout=tick_sec):
                        return
                    now_ts = time.monotonic()
                    with work_cond:
                        if not _ordered_gpu_jobs() and prefetch_in_flight[0] == 0:
                            return
                        due_nodes = [
                            node
                            for nid, (node, due_ts) in list(standby_map.items())
                            if nid not in alive_node_ids and now_ts >= due_ts
                        ]
                    if not due_nodes:
                        continue
                    try:
                        cluster = probe_h3_cluster(due_nodes)
                    except Exception:
                        with work_cond:
                            next_due = time.monotonic() + float(rejoin_probe_interval_sec)
                            for cand in due_nodes:
                                if cand.node_id in standby_map:
                                    standby_map[cand.node_id] = (cand, next_due)
                        continue
                    status_by_id = {item["node_id"]: item for item in cluster.get("nodes", [])}
                    rejoined: list[H3WorkerNode] = []
                    still_down: list[H3WorkerNode] = []
                    for cand in due_nodes:
                        info = status_by_id.get(cand.node_id, {})
                        if info.get("online") and info.get("auth_ok"):
                            rejoined.append(cand)
                        else:
                            still_down.append(cand)
                    with work_cond:
                        if pipeline_done_event.is_set() or (not _ordered_gpu_jobs() and prefetch_in_flight[0] == 0):
                            return
                        next_due = time.monotonic() + float(rejoin_probe_interval_sec)
                        for down_n in still_down:
                            if down_n.node_id in standby_map:
                                standby_map[down_n.node_id] = (down_n, next_due)
                        spawn_list: list[H3WorkerNode] = []
                        for rn in rejoined:
                            if rn.node_id not in alive_node_ids:
                                standby_map.pop(rn.node_id, None)
                                alive_node_ids.add(rn.node_id)
                                spawn_list.append(rn)
                        if spawn_list:
                            work_cond.notify_all()
                    for rn in spawn_list:
                        print(
                            f"[remake-worker] {rn.name} ({rn.node_id}) 已恢复在线，自动热加入多卡并发渲染池！",
                            flush=True,
                        )
                        _spawn_node_worker(rn)

            rejoin_thread = threading.Thread(
                target=_rejoin_monitor,
                name="h3-hot-rejoin",
                daemon=True,
            )
            rejoin_thread.start()

        # 循环 join，确保中途热加入的节点线程也能被完整等待退出
        joined_set: set[int] = set()
        while True:
            with threads_lock:
                pending_join = [t for t in worker_threads if id(t) not in joined_set]
            if not pending_join:
                break
            for t in pending_join:
                t.join()
                joined_set.add(id(t))
        pipeline_done_event.set()
        if rejoin_thread is not None:
            rejoin_thread.join(timeout=2.0)

    for ct in composite_threads:
        ct.join()

    return results_map


def recomposite_remake_job(job_id: str) -> dict[str, Any]:
    """零显卡耗时快速重合成：基于已生成的分镜视频与最新 plan.json 重新执行 FFmpeg 光学精修与音频路由。"""
    plan = load_remake_plan(job_id)
    enabled_shots = [s for s in plan.shots if s.enabled]
    clean_rel, subtitled_rel = composite_remake_masters(job_id, plan)
    done_row = update_remake_job(
        job_id,
        status="done",
        shots_total=len(enabled_shots),
        shots_done=len(enabled_shots),
        output_clean_rel=clean_rel,
        output_subtitled_rel=subtitled_rel,
        progress_text=f"全部完成（共 {len(enabled_shots)} 镜），可直接在线预览与下载成片！",
        error_text="",
    )
    if done_row.get("auto_dubbing"):
        try:
            from drama_studio.dubbing import ensure_linked_dubbing_for_remake_job

            if ensure_linked_dubbing_for_remake_job(job_id) is not None:
                done_row = get_remake_job(job_id)
        except Exception:
            pass
    return done_row


def run_remake_render_job(
    job_id: str,
    h3_client: MiniMaxH3Client | None = None,
    h3_nodes: list[H3WorkerNode] | None = None,
) -> dict[str, Any]:
    """第 3~4 阶段单任务入口：支持多卡 LPT 分镜并发、自动容灾、断点续跑与 FFmpeg 双母版合成。"""
    results = run_remake_render_pipeline(
        job_id,
        claim_next_fn=None,
        h3_client=h3_client,
        h3_nodes=h3_nodes,
    )
    res = results.get(job_id) or get_remake_job(job_id)
    if res.get("status") == "failed":
        raise RuntimeError(res.get("error_text") or "算力生成或合成失败")
    return res


def _mark_job_quota_failed(
    job_id: str,
    detail: str = "",
    *,
    retry_interval_sec: int | None = None,
) -> dict[str, Any]:
    """将因无额度/限流中断的分析任务标为 failed，并注明每 N 分钟自动重试。"""
    from datetime import datetime, timedelta

    interval = config.REMAKE_AGENT_QUOTA_RETRY_SEC if retry_interval_sec is None else retry_interval_sec
    clean_detail = re.sub(r"\s+", " ", (detail or "")).strip()[:180]
    detail_tail = f"：{clean_detail}" if clean_detail else ""
    if interval > 0:
        retry_min = max(1, int(round(interval / 60)))
        next_hm = (datetime.now() + timedelta(seconds=interval)).strftime("%H:%M")
        progress = f"智能体额度不足（约 {next_hm} 自动重试，或恢复后点重试）"
        reason = (
            f"Orca 智能体额度不足或触发限流，系统将每 {retry_min} 分钟自动重试一次"
            f"（下次约 {next_hm}；恢复额度后也可手动点重试）{detail_tail}"
        )
    else:
        progress = "智能体额度不足（已快速中止，可点重试）"
        reason = f"Orca 智能体额度不足或触发限流，已提前释放队列（恢复额度后点重试即可）{detail_tail}"
    next_sid = ""
    try:
        cur_job = get_remake_job(job_id)
        cur_sid = str(cur_job.get("agent_session_id") or "").strip()
        if is_closable_orca_session(cur_sid):
            if close_orca_agent_session(cur_sid, force_stop=True):
                next_sid = f"closed:{cur_sid}"
            else:
                # 若本次关闭偶发失败，保留原句柄留给 cleanup_finished_agent_terminals 重试关闭，绝不泄漏窗口
                next_sid = cur_sid
    except Exception:
        pass
    return update_remake_job(
        job_id,
        status="failed",
        agent_session_id=next_sid,
        progress_text=progress,
        error_text=reason,
    )


def _is_quota_failed_stage2_job(job: dict[str, Any]) -> bool:
    """判断任务是否属于第 2 阶段因无额度/限流失败、可自动冷却重试的工单。"""
    if job.get("status") != "failed":
        return False
    if not is_quota_error_text(str(job.get("error_text") or "")):
        return False
    jid = str(job.get("job_id") or "")
    if not jid:
        return False
    return not (remake_job_dir(jid) / "plan.json").exists()


def get_quota_cooldown_remaining_sec(retry_interval_sec: int | None = None) -> float:
    """若近期刚发生过无额度失败，返回距离下次 30 分钟自动试探的剩余冷却秒数，防止连续打爆整条等待队列。"""
    from datetime import datetime, timezone

    interval = config.REMAKE_AGENT_QUOTA_RETRY_SEC if retry_interval_sec is None else retry_interval_sec
    if interval <= 0:
        return 0.0

    failed_jobs = list_remake_jobs(status="failed", limit=50)
    latest_dt: datetime | None = None
    for job in failed_jobs:
        if not _is_quota_failed_stage2_job(job):
            continue
        try:
            upd = datetime.fromisoformat(str(job["updated_at"]))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if latest_dt is None or upd > latest_dt:
                latest_dt = upd
        except ValueError:
            continue

    if latest_dt is None:
        return 0.0
    elapsed = (datetime.now(timezone.utc) - latest_dt).total_seconds()
    return max(0.0, float(interval) - elapsed)


def requeue_due_quota_failed_jobs(retry_interval_sec: int | None = None) -> int:
    """每满 30 分钟（可配置）自动将最早一条无额度失败任务放回 waiting_analysis 试探恢复；避免同时重放多单。"""
    from datetime import datetime, timezone

    interval = config.REMAKE_AGENT_QUOTA_RETRY_SEC if retry_interval_sec is None else retry_interval_sec
    if interval <= 0:
        return 0
    if has_job_in_status("analyzing"):
        return 0
    if get_quota_cooldown_remaining_sec(interval) > 0:
        return 0

    now_dt = datetime.now(timezone.utc)
    failed_jobs = list_remake_jobs(status="failed", limit=50)
    due_jobs: list[dict[str, Any]] = []
    for job in failed_jobs:
        if not _is_quota_failed_stage2_job(job):
            continue
        try:
            upd = datetime.fromisoformat(str(job["updated_at"]))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if (now_dt - upd).total_seconds() >= interval:
                due_jobs.append(job)
        except ValueError:
            continue

    if not due_jobs:
        return 0

    # 严格按最早提交顺序每次只放回 1 单试探：若额度恢复则陆续放行，若仍无额度则只刷新本单并进入下一轮 30 分钟冷却
    due_jobs.sort(key=lambda x: str(x.get("created_at") or ""))
    target = due_jobs[0]
    retry_min = max(1, int(round(interval / 60)))
    update_remake_job(
        target["job_id"],
        status="waiting_analysis",
        agent_session_id="",
        progress_text=f"额度冷却 {retry_min} 分钟已到，自动重试智能体分析...",
        error_text="",
    )
    return 1


def check_analyzing_jobs_fast(
    *,
    grace_sec: float = 25.0,
    terminal_hits: dict[str, int] | None = None,
) -> int:
    """第一层快检：主动探测 analyzing 任务的 Orca 会话状态，遇到无额度/提前退出时秒级释放队列。"""
    from datetime import datetime, timezone

    analyzing = list_remake_jobs(status="analyzing", limit=20)
    if not analyzing:
        if terminal_hits is not None:
            terminal_hits.clear()
        return 0

    active_ids = {j["job_id"] for j in analyzing}
    if terminal_hits is not None:
        for stale_id in list(terminal_hits.keys()):
            if stale_id not in active_ids:
                terminal_hits.pop(stale_id, None)

    now_dt = datetime.now(timezone.utc)
    failed_count = 0
    for job in analyzing:
        jid = job["job_id"]
        sid = str(job.get("agent_session_id") or "").strip()
        if not sid:
            continue

        # 刚派发出的会话给 25s 启动宽限期，避免尚未切换为 working 时误判
        try:
            upd = datetime.fromisoformat(str(job["updated_at"]))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if (now_dt - upd).total_seconds() < grace_sec:
                continue
        except ValueError:
            pass

        info = inspect_orca_agent_session(sid)
        if not info.get("reachable"):
            continue

        if not info.get("is_finished"):
            if terminal_hits is not None:
                terminal_hits.pop(jid, None)
            continue

        # 再次核对最新数据库状态：若智能体刚好已提交 plan.json 推进到 queued_render，则直接跳过
        latest = get_remake_job(jid)
        if latest["status"] != "analyzing":
            if terminal_hits is not None:
                terminal_hits.pop(jid, None)
            continue

        is_immediate = bool(info.get("is_quota_error")) or info.get("state") in ("error", "failed")
        if not is_immediate and terminal_hits is not None:
            hits = terminal_hits.get(jid, 0) + 1
            terminal_hits[jid] = hits
            # 普通 done 终态连续确认 2 次再标失败，杜绝 CLI 提交瞬间竞态误杀
            if hits < 2:
                continue

        summary = str(info.get("summary") or "").strip()
        detail_tail = f"：{summary}" if summary else ""
        if info.get("is_quota_error"):
            _mark_job_quota_failed(jid, detail=summary)
        else:
            reason = (
                f"Orca 智能体已退出（state={info.get('state')}）但未提交 plan.json，"
                f"已提前释放队列（可点重试）{detail_tail}"
            )
            mark_remake_job_failed(jid, reason)
            if is_closable_orca_session(sid) and close_orca_agent_session(sid, force_stop=True):
                update_remake_job(jid, agent_session_id=f"closed:{sid}")
        if terminal_hits is not None:
            terminal_hits.pop(jid, None)
        failed_count += 1

    return failed_count


def cleanup_finished_agent_terminals(
    *,
    min_age_sec: float = 3.0,
    worker_force_stop_sec: float | None = None,
) -> int:
    """自动释放/关闭已结束分析任务的 Orca 受管 Worker（ctx_*）或终端标签页（term_*），消除窗口积压。"""
    from datetime import datetime, timezone

    candidates = list_finished_jobs_with_open_terminals(limit=50)
    if not candidates:
        return 0
    now_dt = datetime.now(timezone.utc)
    stop_grace = float(
        config.REMAKE_AGENT_WORKER_STOP_GRACE_SEC if worker_force_stop_sec is None else worker_force_stop_sec
    )
    closed_count = 0
    for job in candidates:
        jid = job["job_id"]
        sid = str(job.get("agent_session_id") or "").strip()
        if not is_closable_orca_session(sid):
            continue

        age_sec: float | None = None
        try:
            upd = datetime.fromisoformat(str(job["updated_at"]))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            age_sec = (now_dt - upd).total_seconds()
        except ValueError:
            age_sec = None

        if is_orca_worker_dispatch_id(sid):
            fail_text = f"{job.get('error_text') or ''} {job.get('progress_text') or ''}".lower()
            is_hard_fail = job.get("status") == "failed" and any(
                kw in fail_text for kw in ("超时", "超过", "额度", "已退出", "timeout", "quota")
            )
            # 刚提交完 plan.json/remake-fail 时先尝试优雅 worker-release（若已发 worker_done 则秒关）；
            # 超时/硬失败或超过宽限期仍未 settled 时调用 worker-stop 兜底强关，绝不残留窗口
            allow_force_stop = is_hard_fail or (age_sec is None) or (age_sec >= stop_grace)
            if close_orca_agent_session(sid, force_stop=allow_force_stop):
                update_remake_job(jid, agent_session_id=f"closed:{sid}")
                closed_count += 1
            continue

        if min_age_sec > 0 and age_sec is not None and age_sec < min_age_sec:
            continue
        if close_orca_agent_terminal(sid):
            update_remake_job(jid, agent_session_id=f"closed:{sid}")
            closed_count += 1
    return closed_count


def _resolve_agent_max_concurrent(agent_status: dict[str, Any] | None = None) -> int:
    """解析第 2 阶段智能体分析的最大并发数（worker 模式读取 REMAKE_AGENT_WORKER_MAX_CONCURRENT，默认 1）。"""
    status = agent_status if agent_status is not None else get_auto_agent_status()
    if status.get("dispatch_mode") == "worker":
        return max(1, int(config.REMAKE_AGENT_WORKER_MAX_CONCURRENT))
    return 1


def dispatch_next_waiting_analysis_job() -> dict[str, Any] | None:
    """按并发上限与额度冷却条件认领并派发下一条待分析任务（供后台调度循环与单测直接复用）。"""
    agent_status = get_auto_agent_status()
    if not agent_status.get("active"):
        return None
    max_concurrent = _resolve_agent_max_concurrent(agent_status)
    if count_jobs_in_status("analyzing") >= max_concurrent:
        return None
    if get_quota_cooldown_remaining_sec() > 0:
        return None

    ana_job = claim_next_job(
        "waiting_analysis",
        "analyzing",
        "正在唤起本机 Orca 智能体拉片写词...",
    )
    if ana_job is None:
        return None
    jid = ana_job["job_id"]
    try:
        return dispatch_remake_agent_analysis(jid)
    except Exception as exc:
        try:
            if is_quota_error_text(str(exc)):
                return _mark_job_quota_failed(jid, detail=str(exc))
            return update_remake_job(
                jid,
                status="failed",
                progress_text="唤起 Orca 智能体失败（可点重试）",
                error_text=str(exc),
            )
        except FileNotFoundError:
            # 任务在派发瞬间已被员工从前端删除，静默跳过避免撞死后台派单线程
            return None


def _maybe_run_daily_maintenance() -> dict[str, Any] | None:
    """每日后台执行 1 次轻量自维护：SQLite 在线热备份（保留 7 天）、清理过期会话、归档清理历史复刻与配音中间缓存。"""
    from drama_studio.remake_store import backup_remake_db

    today_str = datetime.now().strftime("%Y-%m-%d")
    if get_remake_meta("last_daily_maintenance_date", "") == today_str:
        return None
    set_remake_meta("last_daily_maintenance_date", today_str)
    backup_info: dict[str, Any] = {}
    try:
        backup_info = backup_remake_db(keep_days=7, date_tag=today_str)
    except Exception:
        pass
    expired_n = cleanup_expired_sessions()
    retention_days = int(config.REMAKE_INTERMEDIATE_RETENTION_DAYS)
    cleanup_res: dict[str, Any] = {"jobs_cleaned": 0, "mb_freed": 0.0}
    dub_res: dict[str, Any] = {"dubbing_done_cleaned": 0, "dubbing_mb_freed": 0.0}
    if retention_days > 0:
        cleanup_res = cleanup_old_remake_intermediates(retention_days=retention_days, dry_run=False)
        dub_res = cleanup_old_dubbing_intermediates(retention_days=retention_days, dry_run=False)
    return {
        "date": today_str,
        "expired_sessions_removed": expired_n,
        "db_backup": backup_info.get("backup_path", ""),
        **cleanup_res,
        **dub_res,
    }


def dispatch_remake_agent_analysis(job_id: str) -> dict[str, Any]:
    """第 2 阶段：唤起本机 Orca 受管 Worker（默认，完单自动关窗）或旧版智能体接单，自动完成拉片写词并入队渲染。"""
    try:
        prev = get_remake_job(job_id)
        prev_sid = str(prev.get("agent_session_id") or "").strip()
        if is_closable_orca_session(prev_sid):
            close_orca_agent_session(prev_sid, force_stop=True)
    except Exception:
        pass
    is_worker_mode = (config.REMAKE_AGENT_DISPATCH_MODE or "worker").strip().lower() not in (
        "launch",
        "legacy",
        "agent_launch",
    )
    if is_worker_mode:
        bot_label = "Orca 受管 Worker"
    else:
        bot_label = f"Orca Bot「{config.REMAKE_AGENT_BOT_NAME}」" if config.REMAKE_AGENT_BOT_NAME else "本机 Orca 智能体"
    update_remake_job(
        job_id,
        status="analyzing",
        progress_text=f"正在唤起{bot_label}接单拉片写词...",
        error_text="",
    )
    receipt = trigger_orca_agent_for_job(job_id)
    session_id = str(receipt.get("session_id") or "")
    actual_bot = str(receipt.get("bot_name") or "").strip()
    if receipt.get("dispatch_mode") == "worker":
        progress_msg = "Orca 受管 Worker 正在看图拉片写词，完成后将自动关闭窗口并排队渲染..."
    else:
        active_label = f"Orca Bot「{actual_bot}」" if actual_bot else "Orca 智能体"
        progress_msg = f"{active_label}正在看图拉片写词，完成后将自动排队渲染..."
    return update_remake_job(
        job_id,
        status="analyzing",
        agent_session_id=session_id,
        progress_text=progress_msg,
        error_text="",
    )


def _try_acquire_worker_lock(lock_path: Path) -> IO[bytes] | None:
    """跨平台非阻塞独占文件锁：确保同一工作区最多只有一个后台调度器，杜绝双实例重复向显卡派单。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            if lock_path.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()}\n".encode("ascii"))
        fh.flush()
        return fh
    except OSError:
        fh.close()
        return None


def _release_worker_lock(fh: IO[bytes] | None) -> None:
    if fh is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


class RemakeWorkerManager:
    """双通道解耦后台调度器（带单实例文件锁防双开重复派单）：
    - 通道 1（CPU + 智能体）：实时处理切镜抽帧与 Orca 智能体拉片，绝不被 GPU 渲染阻塞；
    - 通道 2（多卡 GPU 渲染）：专注认领 queued_render 并以 LPT 策略分镜级并发推给多台 H3 显卡。
    """

    def __init__(self, poll_interval_sec: float = 1.5) -> None:
        self.poll_interval_sec = poll_interval_sec
        self._stop_event = threading.Event()
        self._prep_wake = threading.Event()
        self._render_wake = threading.Event()
        self._prep_thread: threading.Thread | None = None
        self._render_thread: threading.Thread | None = None
        self._lock_fh: IO[bytes] | None = None
        self._last_agent_probe_ts: float = 0.0
        self._agent_terminal_hits: dict[str, int] = {}
        self._qa_terminal_hits: dict[str, int] = {}
        self._autofix_terminal_hits: dict[str, int] = {}
        self._dub_terminal_hits: dict[str, int] = {}

    def start(self) -> None:
        prep_alive = self._prep_thread is not None and self._prep_thread.is_alive()
        render_alive = self._render_thread is not None and self._render_thread.is_alive()
        if prep_alive and render_alive:
            return
        if self._lock_fh is None:
            lock_path = config.REMAKE_JOBS_DIR / ".worker.lock"
            self._lock_fh = _try_acquire_worker_lock(lock_path)
            if self._lock_fh is None:
                # 已有同工作区后台 Worker 持有独占锁：不重复恢复任务、不启动双实例，防止双倍派单抢卡
                return
        recover_interrupted_jobs()
        self._stop_event.clear()
        if not prep_alive:
            self._prep_thread = threading.Thread(
                target=self._prep_loop,
                name="remake-prep-agent-worker",
                daemon=True,
            )
            self._prep_thread.start()
        if not render_alive:
            self._render_thread = threading.Thread(
                target=self._render_loop,
                name="remake-gpu-render-worker",
                daemon=True,
            )
            self._render_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._prep_wake.set()
        self._render_wake.set()
        for t in (self._prep_thread, self._render_thread):
            if t is not None:
                t.join(timeout=3.0)
        self._prep_thread = None
        self._render_thread = None
        _release_worker_lock(self._lock_fh)
        self._lock_fh = None

    def trigger(self) -> None:
        """立刻唤醒切镜/智能体与渲染双通道检查新任务；若后台线程曾意外退出则自动自愈重拉起。"""
        if self._lock_fh is not None and not self._stop_event.is_set():
            if self._prep_thread is None or not self._prep_thread.is_alive():
                self._prep_thread = threading.Thread(
                    target=self._prep_loop,
                    name="remake-prep-agent-worker",
                    daemon=True,
                )
                self._prep_thread.start()
            if self._render_thread is None or not self._render_thread.is_alive():
                self._render_thread = threading.Thread(
                    target=self._render_loop,
                    name="remake-gpu-render-worker",
                    daemon=True,
                )
                self._render_thread.start()
        self._prep_wake.set()
        self._render_wake.set()

    def _prep_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                did_work = False

                # 1. 优先处理所有刚上传的快速切镜任务（多核 CPU，耗时仅数秒，不阻塞 GPU 通道）
                pre_job = claim_next_job("queued_preprocess", "preprocessing", "本机正在多核切镜与抽帧...")
                if pre_job is not None:
                    did_work = True
                    jid = pre_job["job_id"]
                    try:
                        preprocess_remake_job(jid)
                    except Exception as exc:
                        try:
                            update_remake_job(
                                jid,
                                status="failed",
                                progress_text="切镜预处理失败",
                                error_text=f"{exc}\n{traceback.format_exc()[-400:]}",
                            )
                        except FileNotFoundError:
                            pass
                    continue

                # 2. 第一层会话快检（每 20s 主动探测 analyzing 会话状态）+ 30 分钟无额度自动重试 + 20 分钟超时兜底
                now_mono = time.monotonic()
                if (now_mono - self._last_agent_probe_ts) >= 20.0:
                    self._last_agent_probe_ts = now_mono
                    try:
                        check_analyzing_jobs_fast(terminal_hits=self._agent_terminal_hits)
                    except Exception:
                        pass
                    try:
                        check_investigating_feedbacks_fast(terminal_hits=self._qa_terminal_hits)
                    except Exception:
                        pass
                    try:
                        check_running_autofix_fast(terminal_hits=self._autofix_terminal_hits)
                    except Exception:
                        pass
                    try:
                        check_generating_dubbing_scripts_fast(terminal_hits=self._dub_terminal_hits)
                    except Exception:
                        pass
                    try:
                        if requeue_due_quota_failed_jobs() > 0:
                            did_work = True
                    except Exception:
                        pass
                    try:
                        _maybe_run_daily_maintenance()
                    except Exception:
                        pass
                fail_stale_analyzing_jobs(config.REMAKE_AGENT_TIMEOUT_SEC)
                fail_stale_investigating_feedbacks(config.REMAKE_QA_TIMEOUT_SEC)
                fail_stale_autofix_runs(config.REMAKE_AUTOFIX_TIMEOUT_SEC)
                try:
                    fail_stale_generating_dubbing_scripts(config.REMAKE_DUB_SCRIPT_TIMEOUT_SEC)
                except Exception:
                    pass
                try:
                    cleanup_finished_agent_terminals()
                except Exception:
                    pass
                try:
                    cleanup_finished_qa_sessions()
                except Exception:
                    pass
                try:
                    cleanup_finished_autofix_sessions()
                except Exception:
                    pass
                try:
                    cleanup_finished_dubbing_sessions()
                except Exception:
                    pass
                if dispatch_next_waiting_analysis_job() is not None:
                    did_work = True
                    continue
                # 3. 低优先级成片质检员：仅在没有高优切镜与接单派发时顺手派发 1 条反馈排查，绝不抢占生产链路
                try:
                    if dispatch_next_queued_feedback() is not None:
                        did_work = True
                        continue
                except Exception:
                    pass
                # 4. 最低优先级自动修复运维员：每日固定时段批量巡检一次待修复工单（无待修单 0 消耗跳过）
                try:
                    if maybe_run_scheduled_autofix() is not None:
                        did_work = True
                        continue
                except Exception:
                    pass

                if not did_work:
                    self._prep_wake.wait(timeout=self.poll_interval_sec)
                    self._prep_wake.clear()
            except Exception:
                traceback.print_exc()
                time.sleep(1.0)

    def _render_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                ren_job = claim_next_job("queued_render", "generating", "准备连接多卡 MiniMax H3 集群...")
                if ren_job is not None:
                    jid = ren_job["job_id"]
                    try:
                        run_remake_render_pipeline(
                            jid,
                            claim_next_fn=lambda: claim_next_job(
                                "queued_render",
                                "generating",
                                "尾隙预取：提前接入空闲 RTX 5080 算力...",
                            ),
                            stop_event=self._stop_event,
                        )
                    except Exception as exc:
                        try:
                            update_remake_job(
                                jid,
                                status="failed",
                                progress_text="算力生成或合成失败（可点重试断点续跑）",
                                error_text=str(exc),
                            )
                        except FileNotFoundError:
                            pass
                    continue

                self._render_wake.wait(timeout=self.poll_interval_sec)
                self._render_wake.clear()
            except Exception:
                traceback.print_exc()
                time.sleep(1.0)


worker_manager = RemakeWorkerManager()
