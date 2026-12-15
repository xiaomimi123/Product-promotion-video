"""商业高情感 TTS 适配器基类、工厂与批量配音调度器。"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from drama_studio.storage import load_project, probe_media, project_dir, save_project


class TTSConfigError(RuntimeError):
    """未配置所需 API Key 或参数不完整时抛出。"""


def strip_markup_for_tts(text: str) -> str:
    """去除字幕高亮标记【】等符号，保留自然口播文本。"""
    cleaned = re.sub(r"[【】\[\]]", "", text or "")
    return cleaned.strip()


class BaseTTSAdapter(ABC):
    """所有商业 TTS 适配器的统一接口。"""

    provider_name: str = "base"
    display_name: str = "Base TTS"

    @abstractmethod
    def is_configured(self) -> bool:
        """检查环境变量是否已配置完毕。"""

    @abstractmethod
    def missing_env_vars(self) -> list[str]:
        """返回缺失的环境变量名列表。"""

    @abstractmethod
    def synthesize(
        self,
        text: str,
        output_path: Path,
        voice_id: str = "",
        emotion: str = "",
        speed: float = 1.0,
    ) -> Path:
        """将文本合成为本地音频文件并返回输出路径。"""


def get_tts_adapter(provider: str) -> BaseTTSAdapter:
    from drama_studio.tts.doubao import DoubaoTTSAdapter
    from drama_studio.tts.fish_audio import FishAudioTTSAdapter
    from drama_studio.tts.minimax import MiniMaxTTSAdapter

    mapping: dict[str, type[BaseTTSAdapter]] = {
        "minimax": MiniMaxTTSAdapter,
        "doubao": DoubaoTTSAdapter,
        "fish_audio": FishAudioTTSAdapter,
    }
    if provider not in mapping:
        raise TTSConfigError(
            f"当前未启用商业 TTS 引擎（provider={provider!r}）。"
            "你可以在单镜卡片中直接拖入外部配音文件，或在 .env 中配置 minimax / doubao / fish_audio。"
        )
    return mapping[provider]()


def list_tts_providers() -> list[dict[str, Any]]:
    from drama_studio.tts.doubao import DoubaoTTSAdapter
    from drama_studio.tts.fish_audio import FishAudioTTSAdapter
    from drama_studio.tts.minimax import MiniMaxTTSAdapter

    providers: list[dict[str, Any]] = [
        {
            "id": "none",
            "name": "仅手动上传配音（未启用 API）",
            "configured": True,
            "missing_env": [],
        }
    ]
    for cls in (MiniMaxTTSAdapter, DoubaoTTSAdapter, FishAudioTTSAdapter):
        inst = cls()
        providers.append(
            {
                "id": inst.provider_name,
                "name": inst.display_name,
                "configured": inst.is_configured(),
                "missing_env": inst.missing_env_vars(),
            }
        )
    return providers


def synthesize_project_audio(
    project_id: str,
    provider: str | None = None,
    shot_ids: list[str] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """为项目中需要配音的分镜批量调用商业 TTS 并回填音频时长。"""
    project = load_project(project_id)
    chosen = provider or project.render_settings.tts_provider
    adapter = get_tts_adapter(chosen)
    if not adapter.is_configured():
        missing = ", ".join(adapter.missing_env_vars())
        raise TTSConfigError(
            f"{adapter.display_name} 尚未配置 API 密钥，请在 .env 中填写：{missing}。"
            "未配置前可直接在 Web 工作台为各分镜手动拖入配音文件。"
        )

    audio_dir = project_dir(project_id) / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    target_set = set(shot_ids) if shot_ids else None
    generated: list[str] = []
    skipped: list[str] = []

    for shot in project.shots:
        if target_set is not None and shot.shot_id not in target_set:
            continue
        if shot.audio_mode not in ("tts_or_upload", "mix"):
            skipped.append(shot.shot_id)
            continue
        text = strip_markup_for_tts(shot.dialogue)
        if not text:
            skipped.append(shot.shot_id)
            continue
        if shot.audio_path and not overwrite:
            skipped.append(shot.shot_id)
            continue

        out_path = audio_dir / f"{shot.shot_id}_{chosen}.mp3"
        final_path = adapter.synthesize(
            text=text,
            output_path=out_path,
            voice_id=shot.voice_id,
            emotion=shot.emotion,
        )
        info = probe_media(final_path)
        shot.audio_path = final_path.relative_to(project_dir(project_id)).as_posix()
        shot.audio_duration_sec = info["duration_sec"]
        generated.append(shot.shot_id)

    save_project(project)
    return {"provider": chosen, "generated": generated, "skipped": skipped}
