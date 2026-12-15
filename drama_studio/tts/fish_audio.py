"""Fish Audio（鱼声）高表现力网红音色与克隆 TTS 适配器。"""

from __future__ import annotations

from pathlib import Path

import httpx

from drama_studio import config
from drama_studio.tts.base import BaseTTSAdapter, TTSConfigError


class FishAudioTTSAdapter(BaseTTSAdapter):
    provider_name = "fish_audio"
    display_name = "Fish Audio（鱼声网红音色 / 克隆）"

    def is_configured(self) -> bool:
        return bool(config.FISH_AUDIO_API_KEY)

    def missing_env_vars(self) -> list[str]:
        return [] if config.FISH_AUDIO_API_KEY else ["FISH_AUDIO_API_KEY"]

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

        ref_id = voice_id.strip() or config.FISH_AUDIO_DEFAULT_MODEL_ID
        payload: dict[str, object] = {
            "text": text,
            "format": "mp3",
            "mp3_bitrate": 128,
            "normalize": True,
        }
        if ref_id:
            payload["reference_id"] = ref_id

        headers = {
            "Authorization": f"Bearer {config.FISH_AUDIO_API_KEY}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(config.FISH_AUDIO_BASE_URL, json=payload, headers=headers)
            resp.raise_for_status()
            audio_bytes = resp.content

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(audio_bytes)
        return output_path
