"""商业高情感 TTS 适配器包（MiniMax Speech / 豆包语音 / Fish Audio）。"""

from drama_studio.tts.base import (
    BaseTTSAdapter,
    TTSConfigError,
    get_tts_adapter,
    list_tts_providers,
    synthesize_project_audio,
)

__all__ = [
    "BaseTTSAdapter",
    "TTSConfigError",
    "get_tts_adapter",
    "list_tts_providers",
    "synthesize_project_audio",
]
