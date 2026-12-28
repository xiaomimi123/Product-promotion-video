"""复刻工作台各拆分测试集共享的合成音视频、频谱测量与测试登录辅助函数。"""

from __future__ import annotations

import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from drama_studio.demo import _make_demo_clip


def _make_two_scene_reference_video(out_path: Path) -> None:
    """用 FFmpeg 生成一段带明显切镜的两场景竖屏参考视频（共 4 秒，含音轨）。"""
    with tempfile.TemporaryDirectory() as td:
        p1 = Path(td) / "s1.mp4"
        p2 = Path(td) / "s2.mp4"
        _make_demo_clip(p1, "#1e3a8a", 720, 1280, 2.0, 24)
        _make_demo_clip(p2, "#b45309", 720, 1280, 2.0, 24)
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(p1),
            "-i",
            str(p2),
            "-f",
            "lavfi",
            "-t",
            "4.0",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(out_path),
        ]
        subprocess.run(cmd, check=True)


def _register_and_login(client: TestClient, username: str, password: str, display_name: str = "") -> dict:
    r = client.post(
        "/api/auth/register",
        json={"username": username, "password": password, "display_name": display_name},
    )
    assert r.status_code == 200, r.text
    return r.json()["user"]


def _make_tone_clip(out_path: Path, color: str, freq_hz: int, duration_sec: float = 1.6) -> None:
    """生成带指定频率纯音的竖屏测试视频，用于精确频谱校验原声/AI音轨路由。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=736x1280:d={duration_sec:.3f}:r=24",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=44100:duration={duration_sec:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)


def _dominant_freq_hz(video_path: Path, start_sec: float, dur_sec: float) -> float:
    """用 FFT 提取视频指定时间区间的主频率（Hz），用于客观验证音轨来源。"""
    with tempfile.TemporaryDirectory() as td:
        wav_p = Path(td) / "seg.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{dur_sec:.3f}",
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
            ],
            check=True,
        )
        with wave.open(str(wav_p), "rb") as wf:
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        spec = np.abs(np.fft.rfft(arr))
        freqs = np.fft.rfftfreq(arr.size, d=1.0 / sr)
        idx = int(np.argmax(spec[1:]) + 1)
        return float(freqs[idx])


def _make_product_sound_burst_video(out_path: Path, duration_sec: float = 4.6) -> None:
    """生成 4.6s 竖屏测试视频：前后段轻底噪，中间 1.6s~2.9s 有明显的 1800Hz 产品单独音效高潮。"""
    sr = 44100
    n = int(round(duration_sec * sr))
    t = np.arange(n, dtype=np.float32) / sr
    sig = 0.015 * np.sin(2.0 * np.pi * 220.0 * t)
    burst_mask = (t >= 1.6) & (t <= 2.9)
    sig[burst_mask] += 0.45 * np.sin(2.0 * np.pi * 1800.0 * t[burst_mask])
    stereo = np.stack([sig, sig], axis=-1)

    with tempfile.TemporaryDirectory() as td:
        wav_p = Path(td) / "burst.wav"
        sf.write(str(wav_p), stereo, sr, subtype="PCM_16")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c=#1e3a5f:s=720x1280:d={duration_sec:.3f}:r=24",
                "-i",
                str(wav_p),
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-shortest",
                str(out_path),
            ],
            check=True,
        )
