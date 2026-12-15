"""豆包语音 / 火山引擎 TTS 商业适配器。"""

from __future__ import annotations

import base64
import uuid
from pathlib import Path

import httpx

from drama_studio import config
from drama_studio.tts.base import BaseTTSAdapter, TTSConfigError


class DoubaoTTSAdapter(BaseTTSAdapter):
    provider_name = "doubao"
    display_name = "豆包语音（火山引擎抖音爆款音色）"

    def is_configured(self) -> bool:
        return bool(config.DOUBAO_TTS_APP_ID and config.DOUBAO_TTS_ACCESS_TOKEN)

    def missing_env_vars(self) -> list[str]:
        missing: list[str] = []
        if not config.DOUBAO_TTS_APP_ID:
            missing.append("DOUBAO_TTS_APP_ID")
        if not config.DOUBAO_TTS_ACCESS_TOKEN:
            missing.append("DOUBAO_TTS_ACCESS_TOKEN")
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

        payload = {
            "app": {
                "appid": config.DOUBAO_TTS_APP_ID,
                "token": config.DOUBAO_TTS_ACCESS_TOKEN,
                "cluster": config.DOUBAO_TTS_CLUSTER,
            },
            "user": {"uid": "drama-studio"},
            "audio": {
                "voice_type": voice_id.strip() or "BV700_V2_streaming",
                "encoding": "mp3",
                "speed_ratio": speed,
                "volume_ratio": 1.0,
                "pitch_ratio": 1.0,
            },
            "request": {
                "reqid": str(uuid.uuid4()),
                "text": text,
                "text_type": "plain",
                "operation": "query",
            },
        }
        headers = {
            "Authorization": f"Bearer;{config.DOUBAO_TTS_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(config.DOUBAO_TTS_ENDPOINT, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()

        if body.get("code") != 3000 or not body.get("data"):
            raise RuntimeError(f"豆包语音 TTS 返回错误: {body.get('message', body)}")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(base64.b64decode(body["data"]))
        return output_path
