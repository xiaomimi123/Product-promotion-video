"""内置零版权风险的常用短剧反转音效（SFX）与示例氛围 BGM 合成器。"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from drama_studio.config import BGM_DIR, SFX_DIR, ensure_base_dirs

SAMPLE_RATE = 48000

BEAT_DEFAULT_SFX: dict[str, str] = {
    "hook": "hook_whoosh.wav",
    "meme": "meme_ding.wav",
    "twist": "twist_boom.wav",
    "soft_pitch": "pitch_sparkle.wav",
    "cta": "cta_pop.wav",
    "setup": "",
}


def _write_wav(path: Path, samples: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples, -0.95, 0.95)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        stereo = np.column_stack((pcm, pcm)).ravel()
        wf.writeframes(stereo.tobytes())


def ensure_builtin_audio_library() -> None:
    """若 assets/sfx 或 assets/bgm 缺少内置音效，自动合成一套开箱即用的短剧音效库。"""
    ensure_base_dirs()

    # 1. hook_whoosh.wav — 开场快速拉镜/钩子嗖声 (0.42s)
    p = SFX_DIR / "hook_whoosh.wav"
    if not p.exists():
        dur = 0.42
        t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        rng = np.random.default_rng(42)
        noise = rng.normal(0, 1, t.shape)
        # 简易滑动平滑模拟带通扫频 + 低频 sweep
        env = np.sin(np.pi * (t / dur)) ** 1.4
        sweep = np.sin(2 * np.pi * (120 + 680 * (t / dur) ** 1.6) * t) * 0.45
        kernel = np.ones(14) / 14.0
        filtered_noise = np.convolve(noise, kernel, mode="same") * 0.55
        _write_wav(p, (sweep + filtered_noise) * env * 0.85)

    # 2. meme_ding.wav — 玩梗/灵机一动叮咚清脆提示音 (0.48s)
    p = SFX_DIR / "meme_ding.wav"
    if not p.exists():
        dur = 0.48
        t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        sig1 = np.sin(2 * np.pi * 1046.5 * t) * np.exp(-9.0 * t)
        t2 = np.maximum(0.0, t - 0.11)
        sig2 = (t >= 0.11) * np.sin(2 * np.pi * 1567.98 * t2) * np.exp(-8.0 * t2)
        harm = (t >= 0.11) * 0.3 * np.sin(2 * np.pi * 3135.96 * t2) * np.exp(-12.0 * t2)
        _write_wav(p, (sig1 * 0.5 + sig2 * 0.65 + harm) * 0.8)

    # 3. twist_boom.wav — 神反转低音“噔！”冲击波 (0.68s)
    p = SFX_DIR / "twist_boom.wav"
    if not p.exists():
        dur = 0.68
        t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        freq = 155.0 * np.exp(-5.5 * t) + 42.0
        phase = 2 * np.pi * np.cumsum(freq) / SAMPLE_RATE
        sub = np.sin(phase) * np.exp(-4.2 * t)
        punch = np.sin(2 * np.pi * 240 * t) * np.exp(-26.0 * t) * 0.6
        _write_wav(p, np.tanh((sub * 1.4 + punch) * 1.3) * 0.88)

    # 4. pitch_sparkle.wav — 丝滑植入/亮点登场星光琶音 (0.55s)
    p = SFX_DIR / "pitch_sparkle.wav"
    if not p.exists():
        dur = 0.55
        t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        notes = [783.99, 987.77, 1174.66, 1567.98]
        sig = np.zeros_like(t)
        for idx, f in enumerate(notes):
            onset = idx * 0.065
            dt = np.maximum(0.0, t - onset)
            sig += (t >= onset) * np.sin(2 * np.pi * f * dt) * np.exp(-7.5 * dt) * 0.35
        _write_wav(p, sig * 0.9)

    # 5. cta_pop.wav — 结尾引导弹窗波普音效 (0.28s)
    p = SFX_DIR / "cta_pop.wav"
    if not p.exists():
        dur = 0.28
        t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        freq = 320.0 + 720.0 * (t / dur)
        phase = 2 * np.pi * np.cumsum(freq) / SAMPLE_RATE
        sig = np.sin(phase) * np.exp(-13.0 * t)
        _write_wav(p, sig * 0.85)

    # 6. 内置一首轻快节奏感合成示例 BGM（用户随时可放入自己的热门 MP3 到 assets/bgm/）
    bgm_p = BGM_DIR / "builtin_upbeat_loop.wav"
    if not bgm_p.exists():
        dur = 8.0
        t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        bpm = 120.0
        beat_dur = 60.0 / bpm
        chords = [
            (261.63, 329.63, 392.00),  # C
            (220.00, 261.63, 329.63),  # Am
            (174.61, 220.00, 261.63),  # F
            (196.00, 246.94, 293.66),  # G
        ]
        pad = np.zeros_like(t)
        bass = np.zeros_like(t)
        kick = np.zeros_like(t)
        for bar in range(4):
            s = int(bar * 2.0 * SAMPLE_RATE)
            e = int((bar + 1) * 2.0 * SAMPLE_RATE)
            tb = t[s:e] - bar * 2.0
            for f in chords[bar]:
                pad[s:e] += 0.08 * np.sin(2 * np.pi * f * tb)
            bass[s:e] += 0.18 * np.sin(2 * np.pi * (chords[bar][0] / 2.0) * tb) * (0.6 + 0.4 * np.cos(2 * np.pi * 2 * tb))
        for b in range(16):
            onset = b * beat_dur
            s = int(onset * SAMPLE_RATE)
            length = min(int(0.14 * SAMPLE_RATE), len(t) - s)
            if length > 0:
                tk = np.linspace(0, length / SAMPLE_RATE, length, endpoint=False)
                kf = 115.0 * np.exp(-22.0 * tk) + 45.0
                kphase = 2 * np.pi * np.cumsum(kf) / SAMPLE_RATE
                kick[s : s + length] += 0.30 * np.sin(kphase) * np.exp(-16.0 * tk)
        mix = (pad + bass + kick) * 0.75
        _write_wav(bgm_p, mix)
