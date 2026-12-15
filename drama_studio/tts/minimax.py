"""MiniMax Speech (海螺语音 T2A v2) 商业高情感 TTS 适配器。"""

from __future__ import annotations

from pathlib import Path

import httpx

from drama_studio import config
from drama_studio.tts.base import BaseTTSAdapter, TTSConfigError

# 常用中文情绪映射（MiniMax t2a_v2 支持的 emotion 枚举）
EMOTION_MAP = {
    "开心": "happy",
    "激动": "happy",
    "激动安利": "happy",
    "委屈": "sad",
    "难过": "sad",
    "生气": "angry",
    "暴怒": "angry",
    "害怕": "fearful",
    "厌恶": "disgusted",
    "阴阳怪气": "disgusted",
    "震惊": "surprised",
    "反转": "surprised",
    "平静": "neutral",
}


class MiniMaxTTSAdapter(BaseTTSAdapter):
    provider_name = "minimax"
    display_name = "MiniMax Speech（海螺高情感语音）"

    def is_configured(self) -> bool:
        return bool(config.MINIMAX_API_KEY and config.MINIMAX_GROUP_ID)

    def missing_env_vars(self) -> list[str]:
        missing: list[str] = []
        if not config.MINIMAX_API_KEY:
            missing.append("MINIMAX_API_KEY")
        if not config.MINIMAX_GROUP_ID:
            missing.append("MINIMAX_GROUP_ID")
        return missing

    def synthesize(
        self,
        text: str,
        output_path: Path,
        voice_id: str = "",
        emotion: str = "",
        speed: float = 1.0,
    ) -> Path:
        if not self.is_configured():
            raise TTSConfigError(f"缺少环境变量: {', '.join(self.missing_env_vars())}")

        url = f"{config.MINIMAX_TTS_BASE_URL}?GroupId={config.MINIMAX_GROUP_ID}"
        mapped_emotion = EMOTION_MAP.get(emotion.strip(), "neutral")
        voice_setting: dict[str, object] = {
            "voice_id": voice_id.strip() or "male-qn-qingse",
            "speed": speed,
            "vol": 1.0,
            "pitch": 0,
            "emotion": mapped_emotion,
        }
        payload = {
            "model": config.MINIMAX_TTS_MODEL,
            "text": text,
            "stream": False,
            "voice_setting": voice_setting,
            "audio_setting": {
                "sample_rate": 32000,
                "bitrate": 128000,
                "format": "mp3",
                "channel": 1,
            },
        }
        headers = {
            "Authorization": f"Bearer {config.MINIMAX_API_KEY}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()

        base_resp = body.get("base_resp", {})
        if base_resp.get("status_code", 0) != 0:
            raise RuntimeError(f"MiniMax TTS 返回错误: {base_resp}")

        audio_hex = body.get("data", {}).get("audio", "")
        if not audio_hex:
            raise RuntimeError("MiniMax TTS 未返回音频数据")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(bytes.fromhex(audio_hex))
        return output_path
