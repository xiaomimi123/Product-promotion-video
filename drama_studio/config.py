"""全局路径与环境变量配置。"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

PROJECTS_DIR = ROOT_DIR / "projects"
REMAKE_JOBS_DIR = PROJECTS_DIR / "remake_jobs"
ASSETS_DIR = ROOT_DIR / "assets"
PRODUCTS_DIR = ASSETS_DIR / "products"
BGM_DIR = ASSETS_DIR / "bgm"
SFX_DIR = ASSETS_DIR / "sfx"
LEGACY_PRODUCTS_DIR = ROOT_DIR / "tk带货视频" / "产品原图"

# 运行时环境变量
HOST = os.getenv("DRAMA_STUDIO_HOST", "127.0.0.1")
PORT = int(os.getenv("DRAMA_STUDIO_PORT", "8765"))

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8")

DEFAULT_TTS_PROVIDER = os.getenv("DEFAULT_TTS_PROVIDER", "none")

# 商业 TTS 配置（仅从环境变量读取，绝不硬编码）
MINIMAX_API_KEY = os.getenv("MINIMAX_API_KEY", "")
MINIMAX_GROUP_ID = os.getenv("MINIMAX_GROUP_ID", "")
MINIMAX_TTS_MODEL = os.getenv("MINIMAX_TTS_MODEL", "speech-02-hd")
MINIMAX_TTS_BASE_URL = os.getenv("MINIMAX_TTS_BASE_URL", "https://api.minimax.chat/v1/t2a_v2")

DOUBAO_TTS_APP_ID = os.getenv("DOUBAO_TTS_APP_ID", "")
DOUBAO_TTS_ACCESS_TOKEN = os.getenv("DOUBAO_TTS_ACCESS_TOKEN", "")
DOUBAO_TTS_CLUSTER = os.getenv("DOUBAO_TTS_CLUSTER", "volcano_tts")
DOUBAO_TTS_ENDPOINT = os.getenv("DOUBAO_TTS_ENDPOINT", "https://openspeech.bytedance.com/api/v1/tts")

FISH_AUDIO_API_KEY = os.getenv("FISH_AUDIO_API_KEY", "")
FISH_AUDIO_BASE_URL = os.getenv("FISH_AUDIO_BASE_URL", "https://api.fish.audio/v1/tts")
FISH_AUDIO_DEFAULT_MODEL_ID = os.getenv("FISH_AUDIO_DEFAULT_MODEL_ID", "")

# 副机 MiniMax H3 本地视频生成网关（内网优先，公网兜底，从 .env 读取，绝不硬编码真实地址与密钥）
H3_API_BASE_URL = os.getenv("H3_API_BASE_URL", "").rstrip("/")
H3_API_FALLBACK_URL = os.getenv("H3_API_FALLBACK_URL", "").rstrip("/")
H3_API_KEY = os.getenv("H3_API_KEY", "")

DEFAULT_CHINESE_FONT = "Hiragino Sans GB"

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
}


def ensure_base_dirs() -> None:
    """确保基础工作目录存在。"""
    for d in (PROJECTS_DIR, REMAKE_JOBS_DIR, ASSETS_DIR, PRODUCTS_DIR, BGM_DIR, SFX_DIR):
        d.mkdir(parents=True, exist_ok=True)
