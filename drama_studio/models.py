"""单源分镜工程数据结构（Agent、Python CLI 与 Web 审查台共用）。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


BeatType = Literal["hook", "setup", "meme", "twist", "soft_pitch", "cta"]
ShotType = Literal["ai_clip", "real_asset"]
AudioMode = Literal["tts_or_upload", "keep_video_audio", "mix", "mute"]
TransitionType = Literal["cut", "flash_white", "fade"]
SpeedMode = Literal["auto_fit", "trim_only"]
AssetType = Literal["character", "scene", "product", "blender_blockout"]
ShotStatus = Literal["draft", "prompt_ready", "clip_uploaded", "approved"]
TTSProviderName = Literal["none", "minimax", "doubao", "fish_audio"]


class ReferenceShot(BaseModel):
    """参考视频物理切分后的单镜头元数据（供 AI 大脑拉片分析）。"""

    index: int
    start_sec: float
    end_sec: float
    duration_sec: float
    transcript: str = ""
    start_frame: str = ""
    mid_frame: str = ""
    end_frame: str = ""
    analysis_notes: str = ""
    reverse_prompt: str = ""


class ReferenceAnalysis(BaseModel):
    """爆款参考视频拉片元数据。"""

    source_video: str = ""
    source_url: str = ""
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    full_transcript: str = ""
    contact_sheet: str = ""
    shots: list[ReferenceShot] = Field(default_factory=list)


class AssetItem(BaseModel):
    """人物 / 场景 / 产品 / Blender 白模参考资产。"""

    id: str
    name: str
    asset_type: AssetType = "character"
    description: str = ""
    prompt_tags: str = ""
    image_path: str = ""


class CandidateClip(BaseModel):
    """用户生成并回传的单镜头候选视频片段（支持多抽择优）。"""

    clip_id: str
    file_path: str
    label: str = ""
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_audio: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


class Shot(BaseModel):
    """单分镜完整规格：剧本节拍 + 运镜 + 资产引用 + 双提示词 + 配音 + 候选视频 + 包装参数。"""

    shot_id: str
    order: int
    beat: BeatType = "setup"
    shot_type: ShotType = "ai_clip"
    duration_sec: float = 4.0

    # 镜头语言与剧情
    camera_scale: str = "中景"
    camera_movement: str = "固定机位"
    visual_description: str = ""
    dialogue: str = ""
    speaker: str = "旁白"
    voice_id: str = ""
    emotion: str = ""

    # 字幕控制（dialogue 中的【关键词】会自动高亮，也可额外补充 highlight_words）
    subtitle_override: str = ""
    highlight_words: list[str] = Field(default_factory=list)
    subtitle_start_offset_sec: float = 0.0

    # 资产与参考对照
    asset_refs: list[str] = Field(default_factory=list)
    reference_shot_index: int | None = None
    reference_frame_path: str = ""

    # 提示词体系（首帧图 + I2V / T2V 双轨 + 可选 Blender 白模图）
    first_frame_prompt: str = ""
    first_frame_image: str = ""
    blender_blockout_image: str = ""
    i2v_prompt: str = ""
    t2v_prompt: str = ""

    # 音轨与配音
    audio_mode: AudioMode = "tts_or_upload"
    audio_path: str = ""
    audio_duration_sec: float = 0.0
    video_audio_volume: float = 1.0

    # 候选视频片段与裁剪对齐
    candidates: list[CandidateClip] = Field(default_factory=list)
    selected_clip_id: str = ""
    trim_start_sec: float = 0.0
    trim_end_sec: float = 0.0
    speed_mode: SpeedMode = "auto_fit"

    # 包装与转场音效
    transition_out: TransitionType = "cut"
    transition_duration_sec: float = 0.25
    sfx_name: str = "auto"

    # 人机协作审查批注
    review_note: str = ""
    status: ShotStatus = "draft"

    def selected_candidate(self) -> CandidateClip | None:
        if not self.candidates:
            return None
        if self.selected_clip_id:
            for c in self.candidates:
                if c.clip_id == self.selected_clip_id:
                    return c
        return self.candidates[-1]


class RenderSettings(BaseModel):
    """成片剪辑与视觉包装参数。"""

    top_banner_enabled: bool = True
    top_banner_text: str = ""
    subtitle_enabled: bool = True
    subtitle_font: str = "Hiragino Sans GB"
    subtitle_font_size: int = 62
    bgm_path: str = ""
    bgm_volume: float = 0.20
    bgm_ducking: bool = True
    sfx_volume: float = 0.78
    default_transition: TransitionType = "cut"
    tts_provider: TTSProviderName = "none"


class StoryboardProject(BaseModel):
    """完整短剧带货广告工程。"""

    project_id: str
    title: str
    mode: Literal["reference_remake", "original"] = "original"
    aspect_ratio: Literal["9:16", "16:9"] = "9:16"
    fps: int = 30
    product_brief: str = ""
    hook_strategy: str = ""
    compliance_notes: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    reference: ReferenceAnalysis = Field(default_factory=ReferenceAnalysis)
    assets: list[AssetItem] = Field(default_factory=list)
    shots: list[Shot] = Field(default_factory=list)
    render_settings: RenderSettings = Field(default_factory=RenderSettings)
    last_output_video: str = ""
    last_render_at: str = ""
