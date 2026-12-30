"""视频配音工坊（本地 ONNX CPU 真人英文 TTS Kokoro-82M + UVR5 去人声留产品独立声音 + AI 看视频自动写带货对话脚本）：
- 零显卡显存占用（纯 32 线程 CPU ONNX 推理），与双 RTX 5080 视频复刻队列 100% 并发零冲突；
- 原视频产品声音三档保护：直接无损保留原声 / UVR5 MDX-Net ONNX 剥离旧人声保留产品与环境拟音 / 自动扫描产品发声峰值段防台词覆盖；
- 支持美式/英式男女多角色对话与单人带货口播、0.5 秒单句即时试听、FFmpeg 侧链闪避混音、双色对话字幕烧录，及 Orca 受管 Worker 看视频自动写脚本。
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from drama_studio import config
from drama_studio.remake_agent import (
    RemakeAgentError,
    _extract_orca_error_detail,
    _extract_residual_dispatch_id,
    _extract_worker_start_receipt,
    _is_transient_worker_start_error,
    _parse_orca_json,
    _resolve_worktree_selector,
    _run_orca_cli,
    _save_coordinator_state,
    _wait_worker_start_cooldown,
    close_orca_agent_session,
    close_orca_worker_dispatch,
    ensure_orca_coordinator,
    inspect_orca_agent_session,
    is_closable_orca_session,
    is_orca_worker_dispatch_id,
    resolve_orca_bin,
)
from drama_studio.remake_store import (
    _connect,
    get_remake_job,
    init_remake_db,
    remake_job_dir,
    utc_now_iso,
)
from drama_studio.storage import probe_media

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}

DubBgMode = Literal["keep_all", "strip_vocals", "mute_bg"]
DubDuckLevel = Literal["none", "light", "medium", "strong"]
DubScriptStyle = Literal["solo_hook", "duo_dialogue", "problem_solution"]

DUBBING_VOICES: list[dict[str, str]] = [
    {"id": "af_heart", "label": "Heart（美式活力女声 · 带货首选）", "lang": "en-us", "gender": "female", "engine": "kokoro"},
    {"id": "af_bella", "label": "Bella（美式温暖亲切女声 · 真实分享）", "lang": "en-us", "gender": "female", "engine": "kokoro"},
    {"id": "af_nova", "label": "Nova（美式清亮快节奏女声 · 强钩子）", "lang": "en-us", "gender": "female", "engine": "kokoro"},
    {"id": "af_sky", "label": "Sky（美式元气年轻女声 · 闺蜜对话）", "lang": "en-us", "gender": "female", "engine": "kokoro"},
    {"id": "af_jessica", "label": "Jessica（美式专业测评女声）", "lang": "en-us", "gender": "female", "engine": "kokoro"},
    {"id": "af_sarah", "label": "Sarah（美式自然日常女声）", "lang": "en-us", "gender": "female", "engine": "kokoro"},
    {"id": "am_michael", "label": "Michael（美式稳重好物推荐男声）", "lang": "en-us", "gender": "male", "engine": "kokoro"},
    {"id": "am_fenrir", "label": "Fenrir（美式激情开箱/反转男声）", "lang": "en-us", "gender": "male", "engine": "kokoro"},
    {"id": "am_eric", "label": "Eric（美式轻松生活对话男声）", "lang": "en-us", "gender": "male", "engine": "kokoro"},
    {"id": "am_adam", "label": "Adam（美式低沉质感旁白男声）", "lang": "en-us", "gender": "male", "engine": "kokoro"},
    {"id": "bf_emma", "label": "Emma（英式精致女声 · 高级质感）", "lang": "en-gb", "gender": "female", "engine": "kokoro"},
    {"id": "bm_george", "label": "George（英式沉稳绅士男声）", "lang": "en-gb", "gender": "male", "engine": "kokoro"},
    {"id": "edge:en-US-AvaMultilingualNeural", "label": "Edge · Ava（美式女声备用）", "lang": "en-us", "gender": "female", "engine": "edge"},
    {"id": "edge:en-US-AndrewMultilingualNeural", "label": "Edge · Andrew（美式男声备用）", "lang": "en-us", "gender": "male", "engine": "edge"},
]
DUBBING_VOICE_MAP: dict[str, dict[str, str]] = {v["id"]: v for v in DUBBING_VOICES}

DUBBING_STYLE_META: dict[str, dict[str, str]] = {
    "solo_hook": {
        "label": "欧美单人强钩子带货口播",
        "desc": "单人 TikTok 爆款种草节奏：前 2 秒抓痛点/好奇心，中间留白凸显产品原声，结尾自然 CTA",
    },
    "duo_dialogue": {
        "label": "欧美双人情景对话种草",
        "desc": "A/B 两位角色一问一答（如闺蜜/情侣惊叹互动），强代入感且严格错开产品发声瞬间",
    },
    "problem_solution": {
        "label": "痛点吐槽 + 神转折安利",
        "desc": "先吐槽常见痛点再引出产品真香体验，快节奏强共鸣，适合宠物/家居/创意好物",
    },
}

_KOKORO_LOCK = threading.Lock()
_KOKORO_INSTANCE: Any = None
_UVR_LOCK = threading.Lock()
_UVR_SESSION: Any = None


class DubLineItem(BaseModel):
    line_id: str = ""
    speaker: str = "Host"
    voice: str = "af_heart"
    text: str = ""
    start_sec: float = Field(default=0.0, ge=0.0)
    speed: float = Field(default=1.0, ge=0.75, le=1.45)
    volume: float = Field(default=1.0, ge=0.2, le=2.0)


class DubScriptPayload(BaseModel):
    lines: list[DubLineItem] = Field(default_factory=list)
    summary: str = ""
    bg_mode: DubBgMode | None = None


def dubbing_job_dir(dub_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", dub_id)
    if not safe:
        raise ValueError(f"非法配音任务 ID: {dub_id}")
    return config.DUBBING_JOBS_DIR / safe


def ensure_dubbing_job_dirs(dub_id: str) -> Path:
    root = dubbing_job_dir(dub_id)
    for sub in ("input", "audio", "lines", "output"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def init_dubbing_db() -> None:
    """初始化视频配音工坊 SQLite 表结构（幂等，复用 remake.db）。"""
    init_remake_db()
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dubbing_jobs (
                dub_id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL DEFAULT '',
                submitter TEXT NOT NULL DEFAULT '同事',
                source_remake_job_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                product_brief TEXT NOT NULL DEFAULT '',
                source_video_rel TEXT NOT NULL DEFAULT '',
                duration_sec REAL NOT NULL DEFAULT 0.0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                has_source_audio INTEGER NOT NULL DEFAULT 1,
                audio_peaks_json TEXT NOT NULL DEFAULT '[]',
                audio_summary TEXT NOT NULL DEFAULT '',
                contact_sheet_rel TEXT NOT NULL DEFAULT '',
                bg_mode TEXT NOT NULL DEFAULT 'keep_all',
                duck_level TEXT NOT NULL DEFAULT 'medium',
                voice_volume REAL NOT NULL DEFAULT 1.15,
                bg_volume REAL NOT NULL DEFAULT 1.0,
                burn_subtitles INTEGER NOT NULL DEFAULT 1,
                script_style TEXT NOT NULL DEFAULT 'solo_hook',
                script_status TEXT NOT NULL DEFAULT 'idle',
                script_progress_text TEXT NOT NULL DEFAULT '',
                script_error_text TEXT NOT NULL DEFAULT '',
                script_session_id TEXT NOT NULL DEFAULT '',
                lines_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'draft',
                progress_text TEXT NOT NULL DEFAULT '已导入视频，请编写英文台词或点 AI 自动生成脚本',
                error_text TEXT NOT NULL DEFAULT '',
                output_video_rel TEXT NOT NULL DEFAULT '',
                output_audio_rel TEXT NOT NULL DEFAULT '',
                bg_stem_rel TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dub_owner ON dubbing_jobs(owner_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dub_status ON dubbing_jobs(status)")
        conn.commit()


def recover_interrupted_dubbing_jobs() -> int:
    """服务进程启动时自愈：将上次重启/断电意外中断在 rendering 态的配音任务解锁为可重试状态。"""
    init_dubbing_db()
    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            UPDATE dubbing_jobs
            SET status = 'failed',
                progress_text = '上次合成期间服务重启，请重新点击合成',
                error_text = '上次配音合成期间工作台进程发生重启，已自动解锁；请点击「一键合成配音成片」重新生成。',
                updated_at = ?
            WHERE status = 'rendering'
            """,
            (now,),
        )
        conn.commit()
        return int(cur.rowcount or 0)


def is_kokoro_ready() -> bool:
    return config.KOKORO_MODEL_PATH.is_file() and config.KOKORO_VOICES_PATH.is_file()


def is_uvr_ready() -> bool:
    return config.UVR_VOCAL_MODEL_PATH.is_file()


def get_dubbing_status() -> dict[str, Any]:
    orca_bin = resolve_orca_bin()
    return {
        "kokoro_ready": is_kokoro_ready(),
        "uvr_ready": is_uvr_ready(),
        "ai_script_ready": bool(config.REMAKE_AUTO_AGENT_ENABLED and orca_bin),
        "voices": DUBBING_VOICES,
        "styles": DUBBING_STYLE_META,
        "engine_label": "本地 Kokoro-82M ONNX (CPU 0显存)" if is_kokoro_ready() else "Edge Neural TTS (备用)",
        "uvr_label": "本地 UVR5 MDX-Net ONNX (CPU 0显存)" if is_uvr_ready() else "未下载 UVR5 分离模型",
    }


def _ensure_ascii_espeak_config() -> Any:
    """Windows 上 espeak-ng.dll 的 C 层 fopen 不兼容含中文字符路径（如 ai带货视频），自动镜像一份纯 ASCII 目录给 espeak-ng-data。"""
    import espeakng_loader
    from kokoro_onnx import EspeakConfig

    orig_data = Path(espeakng_loader.get_data_path())
    orig_lib = Path(espeakng_loader.get_library_path())
    data_str = str(orig_data)
    if all(ord(c) < 128 for c in data_str):
        return EspeakConfig(lib_path=str(orig_lib), data_path=data_str)

    ascii_base = Path(os.getenv("LOCALAPPDATA") or tempfile.gettempdir()) / "drama_studio_espeak"
    ascii_data = ascii_base / "espeak-ng-data"
    ascii_lib = ascii_base / orig_lib.name
    if not (ascii_data / "phontab").is_file():
        ascii_base.mkdir(parents=True, exist_ok=True)
        shutil.copytree(orig_data, ascii_data, dirs_exist_ok=True)
    if not ascii_lib.is_file() and orig_lib.is_file():
        shutil.copy2(orig_lib, ascii_lib)
    os.environ["ESPEAK_DATA_PATH"] = str(ascii_data)
    return EspeakConfig(lib_path=str(ascii_lib if ascii_lib.is_file() else orig_lib), data_path=str(ascii_data))


def _get_kokoro() -> Any:
    global _KOKORO_INSTANCE
    if _KOKORO_INSTANCE is not None:
        return _KOKORO_INSTANCE
    with _KOKORO_LOCK:
        if _KOKORO_INSTANCE is not None:
            return _KOKORO_INSTANCE
        if not is_kokoro_ready():
            raise RuntimeError("本地 Kokoro-82M ONNX 模型文件缺失，请先下载模型至 assets/models/kokoro/。")
        from kokoro_onnx import Kokoro

        espeak_cfg = _ensure_ascii_espeak_config()
        _KOKORO_INSTANCE = Kokoro(
            str(config.KOKORO_MODEL_PATH),
            str(config.KOKORO_VOICES_PATH),
            espeak_config=espeak_cfg,
        )
        return _KOKORO_INSTANCE


def _get_uvr_session() -> Any:
    global _UVR_SESSION
    if _UVR_SESSION is not None:
        return _UVR_SESSION
    with _UVR_LOCK:
        if _UVR_SESSION is not None:
            return _UVR_SESSION
        if not is_uvr_ready():
            raise RuntimeError("本地 UVR5 去人声模型 Kim_Vocal_2.onnx 缺失，请先下载至 assets/models/uvr/。")
        import onnxruntime as ort

        sess_opts = ort.SessionOptions()
        cpu_n = max(2, min(16, (os.cpu_count() or 8) // 2))
        sess_opts.intra_op_num_threads = cpu_n
        sess_opts.inter_op_num_threads = 2
        _UVR_SESSION = ort.InferenceSession(
            str(config.UVR_VOCAL_MODEL_PATH),
            sess_options=sess_opts,
            providers=["CPUExecutionProvider"],
        )
        return _UVR_SESSION


def _trim_silence_float32(samples: np.ndarray, sr: int, threshold: float = 0.004, pad_ms: int = 35) -> np.ndarray:
    """裁掉语音首尾极静默留白（保留 35ms 自然呼吸边），让配音时间轴精准贴合 start_sec。"""
    if samples.size == 0:
        return samples
    abs_s = np.abs(samples)
    idx = np.where(abs_s >= threshold)[0]
    if idx.size == 0:
        return samples
    pad = int(sr * pad_ms / 1000.0)
    s0 = max(0, int(idx[0]) - pad)
    s1 = min(samples.size, int(idx[-1]) + pad + 1)
    return samples[s0:s1]


def synthesize_line_to_wav(
    text: str,
    out_wav: Path,
    *,
    voice: str = "af_heart",
    speed: float = 1.0,
) -> float:
    """将单句台词合成为 44.1kHz 立体声 WAV（优先纯本地 Kokoro-82M ONNX，支持 Edge TTS 备用），返回精确时长（秒）。"""
    clean_text = re.sub(r"\s+", " ", (text or "").replace("【", "").replace("】", "").strip())
    if not clean_text:
        raise ValueError("台词内容不能为空。")
    clean_speed = max(0.75, min(1.45, float(speed or 1.0)))
    voice_id = (voice or "af_heart").strip()
    meta = DUBBING_VOICE_MAP.get(voice_id)
    out_wav.parent.mkdir(parents=True, exist_ok=True)

    use_edge = voice_id.startswith("edge:") or (not is_kokoro_ready())
    if not use_edge:
        import soundfile as sf

        kokoro = _get_kokoro()
        lang = (meta or {}).get("lang") or ("en-gb" if voice_id.startswith("b") else "en-us")
        actual_voice = voice_id if voice_id in DUBBING_VOICE_MAP else "af_heart"
        with _KOKORO_LOCK:
            samples, sr = kokoro.create(clean_text, voice=actual_voice, speed=clean_speed, lang=lang)
        arr = np.asarray(samples, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        arr = _trim_silence_float32(arr, int(sr))
        tmp_raw = out_wav.with_suffix(".raw.wav")
        sf.write(str(tmp_raw), arr, int(sr), subtype="PCM_16")
        try:
            _ffmpeg_to_stereo_44k(tmp_raw, out_wav)
        finally:
            tmp_raw.unlink(missing_ok=True)
    else:
        edge_voice = voice_id.split("edge:", 1)[1] if voice_id.startswith("edge:") else "en-US-AvaMultilingualNeural"
        rate_pct = int(round((clean_speed - 1.0) * 100))
        rate_str = f"{rate_pct:+d}%"
        tmp_mp3 = out_wav.with_suffix(".edge.mp3")

        async def _run_edge() -> None:
            import edge_tts

            comm = edge_tts.Communicate(clean_text, voice=edge_voice, rate=rate_str)
            await comm.save(str(tmp_mp3))

        try:
            asyncio.run(_run_edge())
        except RuntimeError:
            # 已处于事件循环内时使用独立线程运行
            err_box: list[BaseException] = []

            def _worker() -> None:
                try:
                    asyncio.run(_run_edge())
                except BaseException as exc:  # pragma: no cover
                    err_box.append(exc)

            t = threading.Thread(target=_worker)
            t.start()
            t.join(timeout=30.0)
            if err_box:
                raise err_box[0]
        try:
            _ffmpeg_to_stereo_44k(tmp_mp3, out_wav)
        finally:
            tmp_mp3.unlink(missing_ok=True)

    return _wav_duration_sec(out_wav)


def synthesize_preview_wav_bytes(
    text: str,
    *,
    voice: str = "af_heart",
    speed: float = 1.0,
) -> tuple[bytes, float]:
    """供前端「▶ 单句试听」实时合成内存 WAV 字节流（纯本地 CPU 约 0.3~0.8s 返回）。"""
    with tempfile.TemporaryDirectory(prefix="ds_dub_prev_") as td:
        out_wav = Path(td) / "preview.wav"
        dur = synthesize_line_to_wav(text, out_wav, voice=voice, speed=speed)
        return out_wav.read_bytes(), dur


def _ffmpeg_to_stereo_44k(src: Path, dst: Path) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-c:a",
        "pcm_s16le",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size <= 64:
        raise RuntimeError(f"FFmpeg 音频标准化失败: {proc.stderr[-250:]}")


def _wav_duration_sec(wav_path: Path) -> float:
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate() or 44100
        return round(wf.getnframes() / float(sr), 3)


def separate_vocals_mdx_onnx(
    input_wav: Path,
    out_no_vocals_wav: Path,
    out_vocals_wav: Path | None = None,
) -> dict[str, Any]:
    """纯 ONNX Runtime CPU 运行 UVR5 Kim_Vocal_2.onnx：精准剥离旧人声，完整保留原视频产品独立发声与环境拟音（0 显存占用）。"""
    import soundfile as sf
    from scipy import signal

    t0 = time.monotonic()
    # Kim_Vocal_2.onnx 标准 MDX-Net 参数
    n_fft = 7680
    hop = 1024
    dim_f = 3072
    dim_t = 256
    compensate = 1.009

    # 确保输入是 44.1kHz 立体声 WAV
    with tempfile.TemporaryDirectory(prefix="ds_uvr_in_") as td:
        norm_in = Path(td) / "mix_44k.wav"
        _ffmpeg_to_stereo_44k(input_wav, norm_in)
        mix, sr = sf.read(str(norm_in), dtype="float32", always_2d=True)

    if mix.shape[1] == 1:
        mix = np.repeat(mix, 2, axis=1)
    elif mix.shape[1] > 2:
        mix = mix[:, :2]
    orig_len = mix.shape[0]
    if orig_len < hop:
        out_no_vocals_wav.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_no_vocals_wav), mix, sr, subtype="PCM_16")
        return {"elapsed_sec": round(time.monotonic() - t0, 2), "duration_sec": round(orig_len / float(sr), 2)}

    session = _get_uvr_session()
    input_name = session.get_inputs()[0].name
    win = signal.windows.hann(n_fft, sym=False).astype(np.float32)
    win_sum = float(win.sum())

    # 按重叠分块运行 MDX-Net（每块 256 帧约 5.9s，步进 192 帧平滑 Hann 过渡，避免块边缘爆音）
    chunk_samples = hop * (dim_t - 1)
    trim = n_fft // 2
    gen_size = chunk_samples - 2 * trim
    pad = gen_size - (orig_len % gen_size)
    padded = np.concatenate(
        [np.zeros((trim, 2), dtype=np.float32), mix, np.zeros((pad + trim, 2), dtype=np.float32)],
        axis=0,
    )

    vocal_chunks: list[np.ndarray] = []
    pos = 0
    while pos < orig_len + pad:
        seg = padded[pos : pos + chunk_samples]
        if seg.shape[0] < chunk_samples:
            seg = np.pad(seg, ((0, chunk_samples - seg.shape[0]), (0, 0)), mode="constant")

        # 精确对齐 torch.stft(..., center=True, window=periodic hann) 幅度尺度
        _, _, z_l = signal.stft(seg[:, 0], nperseg=n_fft, noverlap=n_fft - hop, window=win, boundary="zeros", padded=True)
        _, _, z_r = signal.stft(seg[:, 1], nperseg=n_fft, noverlap=n_fft - hop, window=win, boundary="zeros", padded=True)
        z_l = (z_l[:dim_f, :dim_t] * win_sum).astype(np.complex64)
        z_r = (z_r[:dim_f, :dim_t] * win_sum).astype(np.complex64)
        if z_l.shape[1] < dim_t:
            pad_t = dim_t - z_l.shape[1]
            z_l = np.pad(z_l, ((0, 0), (0, pad_t)), mode="constant")
            z_r = np.pad(z_r, ((0, 0), (0, pad_t)), mode="constant")

        spec_in = np.stack([z_l.real, z_l.imag, z_r.real, z_r.imag], axis=0)[None, ...].astype(np.float32)
        with _UVR_LOCK:
            pred = session.run(None, {input_name: spec_in})[0][0]  # (4, dim_f, dim_t)

        n_bins = n_fft // 2 + 1
        full_l = np.zeros((n_bins, pred.shape[2]), dtype=np.complex64)
        full_r = np.zeros((n_bins, pred.shape[2]), dtype=np.complex64)
        full_l[:dim_f, :] = (pred[0] + 1j * pred[1]) / win_sum
        full_r[:dim_f, :] = (pred[2] + 1j * pred[3]) / win_sum

        _, rec_l = signal.istft(full_l, nperseg=n_fft, noverlap=n_fft - hop, window=win, boundary=True)
        _, rec_r = signal.istft(full_r, nperseg=n_fft, noverlap=n_fft - hop, window=win, boundary=True)
        rec = np.stack([rec_l[:chunk_samples], rec_r[:chunk_samples]], axis=1).astype(np.float32)
        vocal_chunks.append(rec[trim : trim + gen_size])
        pos += gen_size

    vocals = np.concatenate(vocal_chunks, axis=0)[:orig_len] * compensate
    vocals = np.clip(vocals, -1.0, 1.0)
    no_vocals = np.clip(mix - vocals, -1.0, 1.0)

    out_no_vocals_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_no_vocals_wav), no_vocals, sr, subtype="PCM_16")
    if out_vocals_wav is not None:
        out_vocals_wav.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_vocals_wav), vocals, sr, subtype="PCM_16")

    def _rms_db(a: np.ndarray) -> float:
        r = float(np.sqrt(np.mean(a * a)))
        return round(20.0 * math.log10(max(r, 1e-6)), 1)

    return {
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "duration_sec": round(orig_len / float(sr), 2),
        "mix_rms_db": _rms_db(mix),
        "vocals_rms_db": _rms_db(vocals),
        "no_vocals_rms_db": _rms_db(no_vocals),
    }


def analyze_video_audio_peaks(video_path: Path, out_mono_wav: Path | None = None) -> dict[str, Any]:
    """扫描原视频 16kHz 音轨能量包络，自动识别「产品发声高潮保护段」，供人工排句与 AI 写脚本主动避让。"""
    with tempfile.TemporaryDirectory(prefix="ds_dub_peak_") as td:
        wav_p = out_mono_wav or (Path(td) / "mono_16k.wav")
        wav_p.parent.mkdir(parents=True, exist_ok=True)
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
            str(wav_p),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=45)
        if proc.returncode != 0 or not wav_p.exists() or wav_p.stat().st_size <= 64:
            return {
                "has_audio": False,
                "peaks": [],
                "summary": "原视频无音轨，可直接自由排布英文配音。",
            }
        try:
            with wave.open(str(wav_p), "rb") as wf:
                sr = wf.getframerate() or 16000
                raw = wf.readframes(wf.getnframes())
            samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception:
            return {"has_audio": True, "peaks": [], "summary": "存在原声音轨（波形解析跳过）。"}

    if samples.size == 0:
        return {"has_audio": False, "peaks": [], "summary": "原视频音轨为空。"}

    win = max(1, int(sr * 0.1))  # 100ms 窗口
    n_win = samples.size // win
    if n_win == 0:
        return {"has_audio": True, "peaks": [], "summary": "原视频过短。"}

    frames = samples[: n_win * win].reshape(n_win, win)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    rms_db = 20.0 * np.log10(np.maximum(rms, 1e-6))
    overall_rms = float(np.sqrt(np.mean(samples * samples)))
    overall_db = round(20.0 * math.log10(max(overall_rms, 1e-6)), 1)

    if overall_db < -48.0:
        return {
            "has_audio": True,
            "peaks": [],
            "summary": f"原视频整体接近静音（{overall_db} dBFS），可放心编排全段配音。",
        }

    median_db = float(np.median(rms_db))
    thresh_db = max(median_db + 5.5, -26.0)
    active = rms_db >= thresh_db

    # 合并相距 <= 0.35s 的邻近高能产品发声段
    raw_segs: list[list[int]] = []
    for idx, flag in enumerate(active):
        if flag:
            if raw_segs and idx - raw_segs[-1][1] <= 3:
                raw_segs[-1][1] = idx
            else:
                raw_segs.append([idx, idx])

    peaks: list[dict[str, Any]] = []
    for s_i, e_i in raw_segs:
        start_s = round(s_i * 0.1, 2)
        end_s = round((e_i + 1) * 0.1, 2)
        if (end_s - start_s) < 0.25:
            continue
        seg_slice = rms_db[s_i : e_i + 1]
        peaks.append(
            {
                "start_sec": start_s,
                "end_sec": end_s,
                "peak_db": round(float(np.max(seg_slice)), 1),
                "rms_db": round(float(np.mean(seg_slice)), 1),
            }
        )
    # 最多保留能量最突出的 8 段
    peaks.sort(key=lambda x: x["peak_db"], reverse=True)
    peaks = sorted(peaks[:8], key=lambda x: x["start_sec"])

    if peaks:
        seg_txt = "、".join(f"{p['start_sec']:.1f}~{p['end_sec']:.1f}s" for p in peaks[:5])
        summary = f"原声均响 {overall_db} dBFS，检测到 {len(peaks)} 处产品/环境发声高潮段（{seg_txt}），配音混音时将自动保留与侧链避让。"
    else:
        summary = f"原声均响 {overall_db} dBFS（音轨平稳），配音时自动保留原声并轻度闪避。"
    return {"has_audio": True, "peaks": peaks, "summary": summary}


def _build_dubbing_contact_sheet(video_path: Path, duration_sec: float, out_path: Path) -> bool:
    """按均匀时间点抽取 6~12 张带精确秒数标签的视频关键帧拼成轻量接触表，供 AI 脚本员看画面写对白。"""
    dur = max(1.0, float(duration_sec or 6.0))
    n_frames = min(12, max(6, int(round(dur / 1.8))))
    tiles: list[tuple[str, Path]] = []
    with tempfile.TemporaryDirectory(prefix="ds_dub_frames_") as td:
        tmp = Path(td)
        for i in range(n_frames):
            ts = min(max(0.1, dur - 0.1), dur * (i + 0.5) / n_frames)
            jpg = tmp / f"f_{i + 1:02d}.jpg"
            cmd = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=240:-2",
                "-q:v",
                "4",
                str(jpg),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20)
            if proc.returncode == 0 and jpg.exists() and jpg.stat().st_size > 200:
                tiles.append((f"{ts:.1f}s", jpg))
        if not tiles:
            return False

        cols = min(4, max(1, len(tiles)))
        rows = (len(tiles) + cols - 1) // cols
        cell_w, cell_h, pad, label_h = 240, 426, 8, 24
        sheet = Image.new("RGB", (cols * cell_w + (cols + 1) * pad, rows * (cell_h + label_h) + (rows + 1) * pad), (245, 247, 250))
        draw = ImageDraw.Draw(sheet)
        for idx, (lbl, fp) in enumerate(tiles):
            r = idx // cols
            c = idx % cols
            x = pad + c * (cell_w + pad)
            y = pad + r * (cell_h + label_h + pad)
            draw.rectangle([x, y, x + cell_w, y + label_h], fill=(15, 23, 42))
            draw.text((x + 8, y + 5), f"T={lbl}", fill=(255, 255, 255))
            try:
                with Image.open(fp) as im:
                    rgb = im.convert("RGB")
                    rgb.thumbnail((cell_w, cell_h), Image.Resampling.LANCZOS)
                    sheet.paste(rgb, (x + (cell_w - rgb.width) // 2, y + label_h + (cell_h - rgb.height) // 2))
            except Exception:
                continue
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(out_path, format="JPEG", quality=84)
        return True


def _dub_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for col, key in (("audio_peaks_json", "audio_peaks"), ("lines_json", "lines")):
        raw = d.pop(col, "[]") or "[]"
        try:
            parsed = json.loads(raw)
            d[key] = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            d[key] = []
    d["has_source_audio"] = bool(d.get("has_source_audio", 1))
    d["burn_subtitles"] = bool(d.get("burn_subtitles", 1))
    return d


def create_dubbing_job(
    source_video_src: Path,
    *,
    owner_user_id: str,
    submitter: str,
    title: str = "",
    source_remake_job_id: str = "",
    product_brief: str = "",
    bg_mode: DubBgMode = "keep_all",
    script_style: DubScriptStyle = "solo_hook",
) -> dict[str, Any]:
    """创建一条视频配音工程：拷贝视频、探测时长、扫描产品发声峰值保护段、生成时间戳拼图。"""
    init_dubbing_db()
    if not source_video_src.exists() or not source_video_src.is_file():
        raise ValueError("找不到待配音的视频文件。")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dub_id = f"dub_{ts}_{uuid.uuid4().hex[:6]}"
    root = ensure_dubbing_job_dirs(dub_id)

    ext = source_video_src.suffix.lower()
    if ext not in VIDEO_EXTS:
        ext = ".mp4"
    dest_video = root / "input" / f"source{ext}"
    shutil.copy2(source_video_src, dest_video)

    meta = probe_media(dest_video)
    dur = round(float(meta.get("duration_sec") or 0.0), 2)
    width = int(meta.get("width") or 1080)
    height = int(meta.get("height") or 1920)
    if dur <= 0.2:
        shutil.rmtree(root, ignore_errors=True)
        raise ValueError("无法识别上传视频的有效时长，请确认文件未损坏。")

    peak_info = analyze_video_audio_peaks(dest_video, out_mono_wav=root / "audio" / "source_16k.wav")
    sheet_path = root / "contact_sheet.jpg"
    sheet_ok = _build_dubbing_contact_sheet(dest_video, dur, sheet_path)

    clean_title = (title or "").strip()[:60] or source_video_src.stem[:40] or f"配音项目 {dub_id}"
    clean_bg = bg_mode if bg_mode in ("keep_all", "strip_vocals", "mute_bg") else "keep_all"
    clean_style = script_style if script_style in DUBBING_STYLE_META else "solo_hook"
    now = utc_now_iso()
    try:
        from drama_studio.web.media_cache import ensure_video_poster

        ensure_video_poster(dest_video, root / "posters", "dub_src", width=360)
    except Exception:
        pass

    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO dubbing_jobs (
                dub_id, owner_user_id, submitter, source_remake_job_id,
                title, product_brief, source_video_rel, duration_sec, width, height,
                has_source_audio, audio_peaks_json, audio_summary, contact_sheet_rel,
                bg_mode, duck_level, voice_volume, bg_volume, burn_subtitles,
                script_style, script_status, lines_json, status, progress_text,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'medium', 1.15, 1.0, 1, ?, 'idle', '[]', 'draft', ?, ?, ?)
            """,
            (
                dub_id,
                (owner_user_id or "").strip(),
                (submitter or "同事").strip()[:24],
                (source_remake_job_id or "").strip()[:48],
                clean_title,
                (product_brief or "").strip()[:500],
                f"input/{dest_video.name}",
                dur,
                width,
                height,
                1 if peak_info["has_audio"] else 0,
                json.dumps(peak_info["peaks"], ensure_ascii=False),
                peak_info["summary"],
                "contact_sheet.jpg" if sheet_ok else "",
                clean_bg,
                clean_style,
                "视频已就绪，可点击「AI 看视频写英文脚本」或手动填写对话台词。",
                now,
                now,
            ),
        )
        conn.commit()
    return get_dubbing_job(dub_id)


def ensure_linked_dubbing_for_remake_job(
    remake_job_id: str,
    *,
    auto_dispatch_script: bool | None = None,
    orca_bin: str | None = None,
) -> dict[str, Any] | None:
    """复刻任务出片完成后，若勾选了联动配音，幂等创建配音工作台草稿（优先纯净无字幕母版）并按配置自动触发 AI 写英文脚本初稿。"""
    from drama_studio.remake_store import get_remake_job, remake_job_dir, update_remake_job

    try:
        rjob = get_remake_job(remake_job_id)
    except FileNotFoundError:
        return None
    if not rjob.get("auto_dubbing") or rjob.get("status") != "done":
        return None

    init_dubbing_db()
    existing_did = str(rjob.get("linked_dub_id") or "").strip()
    if existing_did:
        try:
            return get_dubbing_job(existing_did)
        except FileNotFoundError:
            pass

    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM dubbing_jobs WHERE source_remake_job_id = ? ORDER BY created_at DESC LIMIT 1",
            (remake_job_id,),
        ).fetchone()
    if row is not None:
        existing_job = _dub_row_to_dict(row)
        update_remake_job(remake_job_id, linked_dub_id=existing_job["dub_id"])
        return existing_job

    rdir = remake_job_dir(remake_job_id).resolve()
    rel = (
        str(rjob.get("output_clean_rel") or "").strip()
        or str(rjob.get("output_subtitled_rel") or "").strip()
        or str(rjob.get("reference_video_rel") or "").strip()
    )
    if not rel:
        return None
    src_video = (rdir / rel).resolve()
    if rdir not in src_video.parents or not src_video.is_file():
        return None

    brief_parts = [
        str(rjob.get("title") or "").strip(),
        f"尺寸：{rjob['product_size_spec']}" if str(rjob.get("product_size_spec") or "").strip() else "",
        f"需求备注：{rjob['note']}" if str(rjob.get("note") or "").strip() else "",
    ]
    brief = "；".join(p for p in brief_parts if p)[:500]
    bg_raw = str(rjob.get("auto_dub_bg_mode") or "keep_all")
    clean_bg: DubBgMode = bg_raw if bg_raw in ("keep_all", "strip_vocals", "mute_bg") else "keep_all"  # type: ignore[assignment]
    style_raw = str(rjob.get("auto_dub_style") or "solo_hook")
    clean_style: DubScriptStyle = style_raw if style_raw in DUBBING_STYLE_META else "solo_hook"  # type: ignore[assignment]

    dub_title = f"{(rjob.get('title') or remake_job_id).strip()[:48]} · 配音"
    created = create_dubbing_job(
        src_video,
        owner_user_id=str(rjob.get("owner_user_id") or ""),
        submitter=str(rjob.get("submitter") or "同事"),
        title=dub_title,
        source_remake_job_id=remake_job_id,
        product_brief=brief,
        bg_mode=clean_bg,
        script_style=clean_style,
    )
    update_remake_job(remake_job_id, linked_dub_id=created["dub_id"])

    should_dispatch = (
        bool(rjob.get("auto_dub_auto_script", True))
        if auto_dispatch_script is None
        else bool(auto_dispatch_script)
    )
    if should_dispatch:
        exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
        if exe and config.REMAKE_AUTO_AGENT_ENABLED:
            try:
                created = dispatch_dubbing_script_agent(
                    created["dub_id"],
                    style=clean_style,
                    product_brief=brief,
                    orca_bin=exe,
                )
            except Exception:
                created = get_dubbing_job(created["dub_id"])
    return created


def get_dubbing_job(dub_id: str) -> dict[str, Any]:
    init_dubbing_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM dubbing_jobs WHERE dub_id = ?", (dub_id,)).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到视频配音项目: {dub_id}")
    return _dub_row_to_dict(row)


def list_dubbing_jobs(
    *,
    owner_user_id: str | None = None,
    status: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    init_dubbing_db()
    clauses: list[str] = []
    params: list[Any] = []
    if owner_user_id is not None:
        clauses.append("owner_user_id = ?")
        params.append(owner_user_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(2000, int(limit))))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM dubbing_jobs {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [_dub_row_to_dict(r) for r in rows]


_ALLOWED_DUB_FIELDS = {
    "title",
    "product_brief",
    "bg_mode",
    "duck_level",
    "voice_volume",
    "bg_volume",
    "burn_subtitles",
    "script_style",
    "script_status",
    "script_progress_text",
    "script_error_text",
    "script_session_id",
    "lines_json",
    "status",
    "progress_text",
    "error_text",
    "output_video_rel",
    "output_audio_rel",
    "bg_stem_rel",
}


def update_dubbing_job(dub_id: str, **fields: Any) -> dict[str, Any]:
    init_dubbing_db()
    if "lines" in fields:
        lines_val = fields.pop("lines")
        fields["lines_json"] = json.dumps(lines_val, ensure_ascii=False)
    updates = {k: v for k, v in fields.items() if k in _ALLOWED_DUB_FIELDS}
    if "burn_subtitles" in updates:
        updates["burn_subtitles"] = 1 if updates["burn_subtitles"] else 0
    updates["updated_at"] = utc_now_iso()
    assign = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [dub_id]
    with _connect() as conn:
        cur = conn.execute(f"UPDATE dubbing_jobs SET {assign} WHERE dub_id = ?", vals)
        conn.commit()
        if cur.rowcount == 0:
            raise FileNotFoundError(f"找不到视频配音项目: {dub_id}")
    return get_dubbing_job(dub_id)


def _normalize_lines(raw_lines: list[dict[str, Any]], duration_sec: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    max_t = max(0.0, float(duration_sec or 60.0) - 0.3)
    for idx, item in enumerate(raw_lines, start=1):
        if not isinstance(item, dict):
            continue
        text = re.sub(r"\s+", " ", str(item.get("text") or "").strip())
        if not text:
            continue
        voice = str(item.get("voice") or "af_heart").strip()
        if voice not in DUBBING_VOICE_MAP:
            voice = "af_heart"
        start_sec = max(0.0, min(max_t, round(float(item.get("start_sec") or 0.0), 2)))
        speed = max(0.75, min(1.45, round(float(item.get("speed") or 1.0), 2)))
        vol = max(0.2, min(2.0, round(float(item.get("volume") or 1.0), 2)))
        speaker = str(item.get("speaker") or "Host").strip()[:24] or "Host"
        lid = str(item.get("line_id") or f"L{idx:02d}").strip()[:16]
        out.append(
            {
                "line_id": lid,
                "speaker": speaker,
                "voice": voice,
                "text": text[:360],
                "start_sec": start_sec,
                "speed": speed,
                "volume": vol,
            }
        )
    out.sort(key=lambda x: x["start_sec"])
    for idx, row in enumerate(out, start=1):
        row["line_id"] = f"L{idx:02d}"
    return out


def save_dubbing_script(
    dub_id: str,
    *,
    lines: list[dict[str, Any]],
    bg_mode: str | None = None,
    duck_level: str | None = None,
    voice_volume: float | None = None,
    bg_volume: float | None = None,
    burn_subtitles: bool | None = None,
    product_brief: str | None = None,
    script_style: str | None = None,
    from_agent: bool = False,
) -> dict[str, Any]:
    job = get_dubbing_job(dub_id)
    norm_lines = _normalize_lines(lines, float(job.get("duration_sec") or 30.0))
    upd: dict[str, Any] = {"lines": norm_lines}
    if bg_mode in ("keep_all", "strip_vocals", "mute_bg"):
        upd["bg_mode"] = bg_mode
    if duck_level in ("none", "light", "medium", "strong"):
        upd["duck_level"] = duck_level
    if voice_volume is not None:
        upd["voice_volume"] = max(0.2, min(2.5, round(float(voice_volume), 2)))
    if bg_volume is not None:
        upd["bg_volume"] = max(0.0, min(2.0, round(float(bg_volume), 2)))
    if burn_subtitles is not None:
        upd["burn_subtitles"] = bool(burn_subtitles)
    if product_brief is not None:
        upd["product_brief"] = product_brief.strip()[:500]
    if script_style in DUBBING_STYLE_META:
        upd["script_style"] = script_style
    if from_agent:
        if not norm_lines:
            raise ValueError("AI 提交的脚本中至少需要 1 条有效英文台词。")
        upd["script_status"] = "ready"
        upd["script_progress_text"] = f"AI 已生成 {len(norm_lines)} 句欧美带货配音脚本（可自由修改、试听并合成）"
        upd["script_error_text"] = ""
    return update_dubbing_job(dub_id, **upd)


def delete_dubbing_job(dub_id: str) -> None:
    job = get_dubbing_job(dub_id)
    if job.get("status") == "rendering":
        raise ValueError("该视频正在合成配音中，暂不可删除。")
    prev_sid = str(job.get("script_session_id") or "").strip()
    if is_closable_orca_session(prev_sid):
        close_orca_agent_session(prev_sid, force_stop=True)
    with _connect() as conn:
        conn.execute("DELETE FROM dubbing_jobs WHERE dub_id = ?", (dub_id,))
        conn.commit()
    shutil.rmtree(dubbing_job_dir(dub_id), ignore_errors=True)


def _format_ass_time(sec: float) -> str:
    s = max(0.0, float(sec))
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    rem = s % 60.0
    cs = int(round((rem - int(rem)) * 100))
    sec_i = int(rem)
    if cs >= 100:
        cs = 0
        sec_i += 1
    return f"{h}:{m:02d}:{sec_i:02d}.{cs:02d}"


def _wrap_english_caption(text: str, max_chars: int = 28) -> str:
    words = text.strip().split()
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if cur and len(cand) > max_chars:
            lines.append(cur)
            cur = w
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return r"\N".join(lines[:3])


def _write_dubbing_ass(
    placed_lines: list[dict[str, Any]],
    out_ass: Path,
    *,
    width: int = 1080,
    height: int = 1920,
) -> Path:
    """生成高颜值 TikTok 风格英文对话字幕（双人/多人对话自动用白/暖黄双色区分说话角色）。"""
    speakers: list[str] = []
    for pl in placed_lines:
        sp = str(pl.get("speaker") or "Host")
        if sp not in speakers:
            speakers.append(sp)
    multi_speaker = len(speakers) > 1
    palette = ["&H00FFFFFF", "&H0066E0FF", "&H00B5FFB5", "&H00FFD6A5"]  # ASS BGR: 白、暖黄、薄荷绿、浅蓝

    font_size = max(36, int(round(min(width, height) * 0.052)))
    margin_v = max(140, int(round(height * 0.17)))
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Arial,{font_size},&H00FFFFFF,&H000000FF,&H00121212,&H80000000,-1,0,0,0,100,100,0,0,1,4,1,2,48,48,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events: list[str] = []
    for pl in placed_lines:
        sp = str(pl.get("speaker") or "Host")
        color = palette[speakers.index(sp) % len(palette)] if multi_speaker else "&H00FFFFFF"
        clean_txt = _wrap_english_caption(str(pl.get("text") or "").replace("{", "(").replace("}", ")"))
        if not clean_txt:
            continue
        t0 = _format_ass_time(pl["actual_start_sec"])
        t1 = _format_ass_time(pl["actual_end_sec"])
        events.append(f"Dialogue: 0,{t0},{t1},Default,{sp},0,0,0,,{{\\c{color}}}{clean_txt}")
    out_ass.write_text("\n".join(header + events) + "\n", encoding="utf-8")
    return out_ass


def _ffmpeg_atempo_chain(factor: float) -> str:
    """将任意倍率拆分为合法 FFmpeg atempo 滤镜链（0.5~2.0）。"""
    f = max(0.5, min(2.0, float(factor)))
    return f"atempo={f:.4f}"


def render_dubbing_job(dub_id: str) -> dict[str, Any]:
    """执行视频配音全链路合成（纯 CPU 0 显存）：声源保护提取 → 逐句本地 Kokoro 合成与防重叠对齐 → 侧链闪避混音 → 可选字幕烧录。"""
    import soundfile as sf

    job = get_dubbing_job(dub_id)
    lines = _normalize_lines(job.get("lines") or [], float(job.get("duration_sec") or 30.0))
    if not lines:
        raise ValueError("请至少填写 1 条英文配音台词，或先点击「AI 看视频写英文脚本」。")

    root = ensure_dubbing_job_dirs(dub_id).resolve()
    src_video = (root / job["source_video_rel"]).resolve()
    if not src_video.is_file():
        raise FileNotFoundError(f"找不到原视频文件: {src_video}")

    dur = max(0.5, float(job.get("duration_sec") or probe_media(src_video).get("duration_sec") or 10.0))
    width = int(job.get("width") or 1080)
    height = int(job.get("height") or 1920)
    bg_mode = str(job.get("bg_mode") or "keep_all")
    duck_level = str(job.get("duck_level") or "medium")
    voice_vol = max(0.2, min(2.5, float(job.get("voice_volume") or 1.15)))
    bg_vol = max(0.0, min(2.0, float(job.get("bg_volume") if job.get("bg_volume") is not None else 1.0)))
    burn_subs = bool(job.get("burn_subtitles", True))

    update_dubbing_job(dub_id, status="rendering", progress_text="第 1/3 步：正在处理原视频产品声与环境音轨...", error_text="")

    try:
        # 1. 构建底层产品声/环境音轨（44.1kHz stereo WAV）
        sr = 44100
        total_samples = max(1, int(round(dur * sr)))
        bg_stem_path = root / "audio" / "bg_stem.wav"

        if bg_mode == "mute_bg" or not job.get("has_source_audio"):
            sf.write(str(bg_stem_path), np.zeros((total_samples, 2), dtype=np.float32), sr, subtype="PCM_16")
        else:
            orig_wav = root / "audio" / "source_44k.wav"
            _ffmpeg_to_stereo_44k(src_video, orig_wav)
            if bg_mode == "strip_vocals" and is_uvr_ready():
                update_dubbing_job(dub_id, progress_text="第 1/3 步：UVR5 本地 ONNX 正在剥离旧人声、保留产品独立声音...")
                separate_vocals_mdx_onnx(orig_wav, bg_stem_path, out_vocals_wav=root / "audio" / "stripped_vocals.wav")
            else:
                shutil.copy2(orig_wav, bg_stem_path)

        # 2. 逐句合成真人英文语音并精确排布到时间轴（防撞句、防截尾）
        update_dubbing_job(dub_id, progress_text=f"第 2/3 步：本地 Kokoro 正在合成 {len(lines)} 句欧美英文配音...")
        vo_buf = np.zeros((total_samples, 2), dtype=np.float32)
        placed_lines: list[dict[str, Any]] = []
        cursor_sec = 0.0

        for idx, ln in enumerate(lines):
            raw_line_wav = root / "lines" / f"{ln['line_id']}.wav"
            line_dur = synthesize_line_to_wav(
                ln["text"],
                raw_line_wav,
                voice=ln["voice"],
                speed=ln["speed"],
            )
            start_s = max(float(ln["start_sec"]), cursor_sec)
            next_start = float(lines[idx + 1]["start_sec"]) if idx + 1 < len(lines) else dur
            avail = max(0.4, min(dur - start_s, (next_start - 0.08) - start_s) if next_start > start_s + 0.35 else (dur - start_s))

            # 若本句稍长于可用窗口，轻柔加速最多 1.25x 避免对话抢拍或片尾截断
            final_wav = raw_line_wav
            if line_dur > avail and avail >= 0.4:
                factor = min(1.25, line_dur / avail)
                if factor > 1.03:
                    fitted_wav = root / "lines" / f"{ln['line_id']}_fit.wav"
                    cmd_fit = [
                        "ffmpeg",
                        "-y",
                        "-v",
                        "error",
                        "-i",
                        str(raw_line_wav),
                        "-af",
                        _ffmpeg_atempo_chain(factor),
                        "-ac",
                        "2",
                        "-ar",
                        "44100",
                        "-c:a",
                        "pcm_s16le",
                        str(fitted_wav),
                    ]
                    p_fit = subprocess.run(cmd_fit, capture_output=True, text=True, check=False, timeout=30)
                    if p_fit.returncode == 0 and fitted_wav.exists():
                        final_wav = fitted_wav
                        line_dur = _wav_duration_sec(fitted_wav)

            seg, _ = sf.read(str(final_wav), dtype="float32", always_2d=True)
            if seg.shape[1] == 1:
                seg = np.repeat(seg, 2, axis=1)
            seg = seg * float(ln.get("volume", 1.0))

            s_idx = min(total_samples - 1, max(0, int(round(start_s * sr))))
            take = min(seg.shape[0], total_samples - s_idx)
            if take > 0:
                vo_buf[s_idx : s_idx + take] += seg[:take]
            actual_end = min(dur, start_s + take / float(sr))
            cursor_sec = actual_end + 0.06
            placed_lines.append(
                {
                    **ln,
                    "actual_start_sec": round(start_s, 2),
                    "actual_end_sec": round(actual_end, 2),
                    "duration_sec": round(take / float(sr), 2),
                }
            )

        vo_buf = np.clip(vo_buf, -0.98, 0.98)
        vo_track_path = root / "audio" / "voiceover_track.wav"
        sf.write(str(vo_track_path), vo_buf, sr, subtype="PCM_16")

        # 3. FFmpeg 侧链闪避混音（说话微压、停顿与产品发声瞬间 100% 透出产品原声）+ 封装输出
        update_dubbing_job(dub_id, progress_text="第 3/3 步：FFmpeg 侧链闪避混音与成片导出...")
        mixed_wav_path = root / "output" / "dubbed_mix.wav"
        duck_ratios = {"none": 0.0, "light": 2.2, "medium": 4.0, "strong": 7.0}
        ratio = duck_ratios.get(duck_level, 4.0)

        if ratio > 0.1 and bg_vol > 0.01 and bg_mode != "mute_bg":
            af_complex = (
                f"[0:a]volume={bg_vol:.3f}[bg];"
                f"[1:a]volume={voice_vol:.3f},asplit=2[vo_sc][vo_mix];"
                f"[bg][vo_sc]sidechaincompress=threshold=0.018:ratio={ratio:.2f}:attack=25:release=220:makeup=1[bg_duck];"
                f"[bg_duck][vo_mix]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[outa]"
            )
        else:
            af_complex = (
                f"[0:a]volume={bg_vol:.3f}[bg];"
                f"[1:a]volume={voice_vol:.3f}[vo];"
                f"[bg][vo]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[outa]"
            )

        cmd_mix = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(bg_stem_path),
            "-i",
            str(vo_track_path),
            "-filter_complex",
            af_complex,
            "-map",
            "[outa]",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-c:a",
            "pcm_s16le",
            str(mixed_wav_path),
        ]
        p_mix = subprocess.run(cmd_mix, capture_output=True, text=True, check=False, timeout=90)
        if p_mix.returncode != 0 or not mixed_wav_path.exists():
            raise RuntimeError(f"FFmpeg 侧链混音失败: {p_mix.stderr[-300:]}")

        out_mp4 = root / "output" / "dubbed_final.mp4"
        if burn_subs:
            ass_path = _write_dubbing_ass(placed_lines, root / "output" / "dubbed.ass", width=width, height=height)
            ass_esc = ass_path.resolve().as_posix().replace(":", r"\:")
            cmd_vid = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(src_video),
                "-i",
                str(mixed_wav_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                f"ass='{ass_esc}'",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "19",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(out_mp4),
            ]
        else:
            cmd_vid = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(src_video),
                "-i",
                str(mixed_wav_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(out_mp4),
            ]
        p_vid = subprocess.run(cmd_vid, capture_output=True, text=True, check=False, timeout=180)
        if p_vid.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size < 1024:
            raise RuntimeError(f"FFmpeg 导出配音视频失败: {p_vid.stderr[-300:]}")

        try:
            from drama_studio.web.media_cache import ensure_video_poster

            ensure_video_poster(out_mp4, root / "posters", "dub_out", width=360)
            if src_video.is_file():
                ensure_video_poster(src_video, root / "posters", "dub_src", width=360)
        except Exception:
            pass

        return update_dubbing_job(
            dub_id,
            status="done",
            lines=placed_lines,
            output_video_rel="output/dubbed_final.mp4",
            output_audio_rel="output/dubbed_mix.wav",
            bg_stem_rel="audio/bg_stem.wav",
            progress_text=f"配音成片已生成（共 {len(placed_lines)} 句，已完整保留原产品声音）",
            error_text="",
        )
    except Exception as exc:
        update_dubbing_job(
            dub_id,
            status="failed",
            progress_text="配音合成失败（可调整参数后重试）",
            error_text=str(exc)[:600],
        )
        raise


# =====================================================================
# AI 看视频自动写欧美带货口播 / 多人对话脚本（复用 Orca 受管 Worker 自动关窗）
# =====================================================================


def _build_dubbing_script_brief(dub_id: str, *, style: str, product_brief: str, extra_instruction: str) -> tuple[Path, Path]:
    job = get_dubbing_job(dub_id)
    root = ensure_dubbing_job_dirs(dub_id).resolve()
    dur = float(job.get("duration_sec") or 10.0)
    peaks = job.get("audio_peaks") or []
    sheet_rel = str(job.get("contact_sheet_rel") or "")
    sheet_abs = (root / sheet_rel).resolve() if sheet_rel else None

    style_info = DUBBING_STYLE_META.get(style, DUBBING_STYLE_META["solo_hook"])
    voices_ref = "\n".join(
        f"  - `{v['id']}`: {v['label']}"
        for v in DUBBING_VOICES
        if v["engine"] == "kokoro"
    )
    peak_lines = (
        "\n".join(f"  - `{p['start_sec']:.1f}s ~ {p['end_sec']:.1f}s` (peak {p['peak_db']} dBFS) — 🔊 优先留白或在其前引导，绝不强行盖过产品声" for p in peaks)
        if peaks
        else "  - （未检测到强瞬态峰值，可按画面节奏自然留出呼吸停顿）"
    )

    repo_root = str(config.ROOT_DIR.resolve())
    submit_cmd = f'uv --directory "{repo_root}" run --no-sync drama-studio dubbing-submit-script {dub_id} --file "{root / "ai_script.json"}"'
    brief_md = "\n".join(
        [
            f"# 欧美 TikTok 带货视频配音脚本任务 (`{dub_id}`)",
            "",
            f"- **视频标题**：{job['title']}",
            f"- **视频总时长**：`{dur:.2f}s`（最后一句预计说完时间必须 `<= {max(1.0, dur - 0.3):.2f}s`）",
            f"- **风格要求**：`{style}` — {style_info['label']}（{style_info['desc']}）",
            f"- **产品卖点 / 补充信息**：{product_brief or '（以画面内容为准，提炼最抓眼球的痛点与使用亮点）'}",
            f"- **额外创作要求**：{extra_instruction or '（无）'}",
            f"- **视频时间轴关键帧拼图（必看，严禁读整条 mp4）**：`{sheet_abs}`" if sheet_abs and sheet_abs.exists() else "- **关键帧拼图**：无",
            "",
            "## 原视频产品发声保护段（必须避让或巧用）",
            peak_lines,
            "",
            "## 可选本地 Kokoro-82M 真人欧美音色（仅限以下 voice ID）",
            voices_ref,
            "",
            "## 写作硬性铁律",
            "1. **纯正地道欧美 TikTok 口语（English only）**：简短、有感染力、像真实欧美博主或朋友聊天，禁止书面翻译腔与平台违禁词（best/100%/guaranteed）；",
            "2. **严格按语速卡时长**：每句按 **2.5~2.9 英文词/秒** 估算，相邻句子留 `0.15~0.35s` 自然气口；如果看到「产品发声保护段」，可以在保护段前一句说如 `Wait, listen to this—` 然后留白 `0.8~1.3s` 让产品原声完整透出；",
            "3. **多人对话模式（`duo_dialogue`）**：必须配置 2 个对比鲜明的角色与不同音色（如 `af_heart` + `am_michael` 或 `af_heart` + `af_sky`），交替互动；单人模式固定 1 个最贴合画面的主讲音色；",
            f"4. 将最终 JSON 写入 `{root / 'ai_script.json'}` 并立刻执行 CLI 提交：",
            "   ```json",
            '   {"summary": "一句话中文脚本亮点说明", "lines": [{"speaker": "Maya", "voice": "af_heart", "start_sec": 0.2, "speed": 1.05, "text": "Okay, stop scrolling if your dog gets bored alone!"}]}',
            "   ```",
            f"   提交命令：`{submit_cmd}`",
        ]
    )
    brief_path = root / "dubbing_brief.md"
    brief_path.write_text(brief_md, encoding="utf-8")
    return brief_path, sheet_abs or brief_path


def dispatch_dubbing_script_agent(
    dub_id: str,
    *,
    style: str = "solo_hook",
    product_brief: str = "",
    extra_instruction: str = "",
    orca_bin: str | None = None,
    timeout_sec: float = 20.0,
) -> dict[str, Any]:
    """派发 Orca 受管 Worker（配音脚本员）看关键帧拼图与产品发声段，自动写欧美英文带货对话脚本并完单关窗。"""
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError("未找到本机 Orca CLI，无法唤起 AI 自动写配音脚本。")

    job = get_dubbing_job(dub_id)
    prev_sid = str(job.get("script_session_id") or "").strip()
    if is_closable_orca_session(prev_sid):
        close_orca_agent_session(prev_sid, force_stop=True, orca_bin=exe)

    clean_style = style if style in DUBBING_STYLE_META else "solo_hook"
    clean_brief = (product_brief or job.get("product_brief") or "").strip()[:500]
    brief_path, sheet_path = _build_dubbing_script_brief(
        dub_id,
        style=clean_style,
        product_brief=clean_brief,
        extra_instruction=(extra_instruction or "").strip()[:300],
    )
    root = dubbing_job_dir(dub_id).resolve()

    update_dubbing_job(
        dub_id,
        script_style=clean_style,
        product_brief=clean_brief,
        script_status="generating",
        script_progress_text="正在唤起 AI 配音脚本员看画面写欧美带货英文台词...",
        script_error_text="",
    )

    try:
        from drama_studio.orca_worker import start_managed_orca_worker

        chosen_model = (config.REMAKE_DUB_WORKER_MODEL or "gemini-helium").strip()
        chosen_effort = (config.REMAKE_DUB_WORKER_EFFORT or "medium").strip()
        repo_root = str(config.ROOT_DIR.resolve())
        submit_cmd = f'uv --directory "{repo_root}" run --no-sync drama-studio dubbing-submit-script {dub_id} --file "{root / "ai_script.json"}"'
        fail_cmd = f'uv --directory "{repo_root}" run --no-sync drama-studio dubbing-fail-script {dub_id} --reason "..."'

        prompt_text = (
            f"你是 8767 局域网工作台的「{config.REMAKE_DUB_BOT_NAME}」。"
            f"请极速完成配音任务 `{dub_id}` 的欧美英文带货台词脚本创作（严禁翻查仓库源码或读取整条 mp4）：\n"
            f"1. 单轮并行只读 `{brief_path}`"
            + (f" 与视频关键帧拼图 `{sheet_path}`" if sheet_path.exists() and sheet_path != brief_path else "")
            + "；\n"
            f"2. 按简报中的视频总时长、风格要求与产品发声保护段，写出地道自然的欧美英文带货口播/对话 JSON 保存到 `{root / 'ai_script.json'}`；\n"
            f"3. 执行 `{submit_cmd}` 回写脚本（若异常执行 `{fail_cmd}`）；\n"
            "4. 命令成功后立即发送 worker_done 并结束。"
        )

        spec_path = root / "dubbing_worker_prompt.md"
        spec_path.write_text(
            "\n".join(
                [
                    f"# 配音脚本任务：{dub_id}",
                    "",
                    prompt_text,
                    "",
                    "## 严格红线",
                    "- 严禁读取整条 `.mp4` 视频文件或翻查仓库源码；",
                    "- 仅输出地道欧美 TikTok 带货英文口播/对话，并严格避让简报中的「产品发声保护段」；",
                    f"- 写完 `{root / 'ai_script.json'}` 后必须执行 `{submit_cmd}`，退出码为 0 后立即发送 `worker_done` 结束。",
                ]
            ),
            encoding="utf-8",
        )

        receipt = start_managed_orca_worker(
            task_title=f"配音脚本 {dub_id}",
            spec_file=spec_path,
            role_label="AI 配音脚本员",
            orca_bin=exe,
            model=chosen_model,
            effort=chosen_effort,
            timeout_sec=max(timeout_sec, 45.0),
            run_cli_fn=_run_orca_cli,
            ensure_coord_fn=ensure_orca_coordinator,
            resolve_worktree_fn=_resolve_worktree_selector,
            wait_cooldown_fn=_wait_worker_start_cooldown,
        )
        dispatch_id = receipt["dispatch_id"]

        (root / "dubbing_dispatch.json").write_text(
            json.dumps(
                {
                    "dub_id": dub_id,
                    "dispatch_id": dispatch_id,
                    "terminal": receipt["terminal"],
                    "dispatched_at": utc_now_iso(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return update_dubbing_job(
            dub_id,
            script_status="generating",
            script_session_id=dispatch_id,
            script_progress_text="AI 正在看画面与产品发声段撰写欧美带货脚本（约 15~30 秒）...",
            script_error_text="",
        )
    except Exception as exc:
        update_dubbing_job(
            dub_id,
            script_status="failed",
            script_progress_text="AI 脚本生成失败（可点击重试或手动填写）",
            script_error_text=str(exc)[:400],
        )
        raise


def mark_dubbing_script_failed(dub_id: str, reason: str) -> dict[str, Any]:
    return update_dubbing_job(
        dub_id,
        script_status="failed",
        script_progress_text="AI 脚本生成失败",
        script_error_text=(reason or "AI 写词异常")[:400],
    )


def release_dubbing_worker_if_external(dub_id: str, *, orca_bin: str | None = None) -> bool:
    from drama_studio.orca_worker import release_external_worker_session

    try:
        job = get_dubbing_job(dub_id)
    except Exception:
        return False
    sid = str(job.get("script_session_id") or "").strip()
    disp_f = dubbing_job_dir(dub_id) / "dubbing_dispatch.json"
    if release_external_worker_session(sid, dispatch_json_path=disp_f, orca_bin=orca_bin):
        update_dubbing_job(dub_id, script_session_id=f"closed:{sid}")
        return True
    return False


def cleanup_finished_dubbing_sessions(*, orca_bin: str | None = None, min_age_sec: float = 4.0) -> int:
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        return 0
    init_dubbing_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM dubbing_jobs
            WHERE script_status != 'generating'
              AND (script_session_id LIKE 'ctx_%' OR script_session_id LIKE 'term_%')
            ORDER BY updated_at ASC LIMIT 20
            """
        ).fetchall()
    if not rows:
        return 0
    now_dt = datetime.now(timezone.utc)
    grace = max(float(min_age_sec), float(config.REMAKE_AGENT_WORKER_STOP_GRACE_SEC))
    closed = 0
    for r in rows:
        job = _dub_row_to_dict(r)
        sid = str(job.get("script_session_id") or "").strip()
        if not is_closable_orca_session(sid):
            continue
        age_sec = 9999.0
        try:
            upd = datetime.fromisoformat(str(job.get("updated_at") or ""))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            age_sec = (now_dt - upd).total_seconds()
        except ValueError:
            pass
        if min_age_sec > 0 and age_sec < min_age_sec:
            continue
        force_stop = True
        if is_orca_worker_dispatch_id(sid):
            force_stop = (job.get("script_status") == "failed") or (age_sec >= grace)
        if close_orca_agent_session(sid, force_stop=force_stop, orca_bin=exe):
            update_dubbing_job(job["dub_id"], script_session_id=f"closed:{sid}")
            closed += 1
    return closed


def fail_stale_generating_dubbing_scripts(timeout_sec: int) -> int:
    if timeout_sec <= 0:
        return 0
    init_dubbing_db()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    expired: list[str] = []
    with _connect() as conn:
        rows = conn.execute("SELECT dub_id, updated_at FROM dubbing_jobs WHERE script_status = 'generating'").fetchall()
        for r in rows:
            try:
                upd = datetime.fromisoformat(str(r["updated_at"]))
                if upd.tzinfo is None:
                    upd = upd.replace(tzinfo=timezone.utc)
                if (now_dt - upd).total_seconds() >= timeout_sec:
                    expired.append(str(r["dub_id"]))
            except ValueError:
                continue
        for did in expired:
            conn.execute(
                """
                UPDATE dubbing_jobs
                SET script_status = 'failed',
                    script_progress_text = 'AI 脚本生成超时（可重试或手动填写）',
                    script_error_text = ?,
                    updated_at = ?
                WHERE dub_id = ? AND script_status = 'generating'
                """,
                (f"配音脚本员超过 {timeout_sec}s 未回写台词，已自动释放。", now_iso, did),
            )
        conn.commit()
    return len(expired)


def check_generating_dubbing_scripts_fast(
    *,
    terminal_hits: dict[str, int] | None = None,
    orca_bin: str | None = None,
) -> int:
    init_dubbing_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM dubbing_jobs WHERE script_status = 'generating' LIMIT 10").fetchall()
    running = [_dub_row_to_dict(r) for r in rows]
    hits = terminal_hits if terminal_hits is not None else {}
    active_ids = {j["dub_id"] for j in running}
    for old in list(hits):
        if old not in active_ids:
            hits.pop(old, None)
    if not running:
        return 0
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        return 0
    now_dt = datetime.now(timezone.utc)
    changed = 0
    for job in running:
        did = job["dub_id"]
        sid = str(job.get("script_session_id") or "").strip()
        if not sid:
            continue
        try:
            upd = datetime.fromisoformat(str(job.get("updated_at") or ""))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if (now_dt - upd).total_seconds() < 20.0:
                continue
        except ValueError:
            pass
        probe = inspect_orca_agent_session(sid, orca_bin=exe)
        if not probe.get("reachable"):
            continue
        if probe.get("is_quota_error"):
            hits.pop(did, None)
            mark_dubbing_script_failed(did, f"配音脚本员额度不足：{probe.get('summary') or '限流'}")
            if is_closable_orca_session(sid) and close_orca_agent_session(sid, force_stop=True, orca_bin=exe):
                update_dubbing_job(did, script_session_id=f"closed:{sid}")
            changed += 1
        elif probe.get("is_finished"):
            hits[did] = hits.get(did, 0) + 1
            if hits[did] < 2:
                continue
            hits.pop(did, None)
            mark_dubbing_script_failed(did, f"配音脚本员已退出但未回写脚本：{probe.get('summary') or ''}")
            if is_closable_orca_session(sid) and close_orca_agent_session(sid, force_stop=True, orca_bin=exe):
                update_dubbing_job(did, script_session_id=f"closed:{sid}")
            changed += 1
        else:
            hits.pop(did, None)
    return changed


def cleanup_old_dubbing_intermediates(
    retention_days: int = 7,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """清理超过保留天数的配音中间 WAV 缓存与超期废弃草稿（100% 保留已完成配音的 output/ 成片 MP4、原片与接触表）。"""
    from datetime import timedelta

    if int(retention_days) < 1:
        raise ValueError("保留天数 retention_days 至少为 1 天。")
    init_dubbing_db()
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=int(retention_days))

    with _connect() as conn:
        rows = conn.execute(
            "SELECT dub_id, status, script_status, output_video_rel, updated_at, created_at FROM dubbing_jobs"
        ).fetchall()

    done_cleaned = 0
    drafts_removed = 0
    files_removed = 0
    bytes_freed = 0

    for r in rows:
        did = str(r["dub_id"])
        st = str(r["status"] or "")
        sc_st = str(r["script_status"] or "")
        ts_raw = str(r["updated_at"] or r["created_at"] or "").strip()
        if not ts_raw:
            continue
        try:
            dt = datetime.fromisoformat(ts_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if dt >= cutoff_dt:
            continue

        root = dubbing_job_dir(did)
        if st == "done":
            out_rel = str(r["output_video_rel"] or "").strip()
            if not out_rel or not (root / out_rel).is_file():
                continue
            job_files = 0
            job_bytes = 0
            for sub_name in ("audio", "lines"):
                sub_dir = root / sub_name
                if not sub_dir.is_dir():
                    continue
                for fp in list(sub_dir.iterdir()):
                    if fp.is_file():
                        job_bytes += fp.stat().st_size
                        job_files += 1
                        if not dry_run:
                            fp.unlink(missing_ok=True)
                if not dry_run:
                    try:
                        sub_dir.rmdir()
                    except OSError:
                        pass
            if job_files > 0:
                done_cleaned += 1
                files_removed += job_files
                bytes_freed += job_bytes
        elif st == "draft" and sc_st != "generating":
            draft_bytes = 0
            draft_files = 0
            if root.is_dir():
                for fp in root.rglob("*"):
                    if fp.is_file():
                        draft_bytes += fp.stat().st_size
                        draft_files += 1
            if not dry_run:
                shutil.rmtree(root, ignore_errors=True)
                with _connect() as conn:
                    conn.execute("DELETE FROM dubbing_jobs WHERE dub_id = ? AND status = 'draft'", (did,))
                    conn.commit()
            drafts_removed += 1
            files_removed += draft_files
            bytes_freed += draft_bytes

    return {
        "dubbing_done_cleaned": done_cleaned,
        "dubbing_abandoned_drafts_removed": drafts_removed,
        "dubbing_files_removed": files_removed,
        "dubbing_bytes_freed": bytes_freed,
        "dubbing_mb_freed": round(bytes_freed / (1024 * 1024), 2),
    }
