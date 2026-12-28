"""全局路径与环境变量配置。"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

PROJECTS_DIR = ROOT_DIR / "projects"
REMAKE_JOBS_DIR = PROJECTS_DIR / "remake_jobs"
IMAGE_STUDIO_DIR = PROJECTS_DIR / "image_studio_jobs"
DUBBING_JOBS_DIR = PROJECTS_DIR / "dubbing_jobs"
ASSETS_DIR = ROOT_DIR / "assets"
MODELS_DIR = ASSETS_DIR / "models"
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
# 多机并发算力节点池（逗号分隔：名称|http://IP:8100/api/v1|API_KEY；留空时自动回退单节点配置）
H3_WORKERS_RAW = os.getenv("H3_WORKERS", "").strip()


def parse_h3_workers(raw: str | None = None) -> list[dict[str, str]]:
    """解析多台 H3 算力节点配置，未配置 H3_WORKERS 时向下兼容单节点环境变量。"""
    spec = (H3_WORKERS_RAW if raw is None else raw).strip()
    nodes: list[dict[str, str]] = []
    if spec:
        entries = [part.strip() for part in spec.replace(";", ",").split(",") if part.strip()]
        for idx, entry in enumerate(entries, start=1):
            parts = [p.strip() for p in entry.split("|")]
            if len(parts) == 1:
                name, url, key = f"算力节点{idx}", parts[0], H3_API_KEY
            elif len(parts) == 2:
                name, url, key = parts[0] or f"算力节点{idx}", parts[1], H3_API_KEY
            else:
                name = parts[0] or f"算力节点{idx}"
                url = parts[1]
                key = parts[2] or H3_API_KEY
            url = url.rstrip("/")
            if not url:
                continue
            nodes.append(
                {
                    "node_id": f"node_{idx}",
                    "name": name,
                    "base_url": url,
                    "fallback_url": "",
                    "api_key": key,
                }
            )
        if nodes:
            return nodes

    if H3_API_BASE_URL or H3_API_FALLBACK_URL:
        return [
            {
                "node_id": "node_1",
                "name": "主算力节点",
                "base_url": H3_API_BASE_URL,
                "fallback_url": H3_API_FALLBACK_URL,
                "api_key": H3_API_KEY,
            }
        ]
    return []

# 局域网复刻工作台 · 第 2 步自动唤起本机 Orca 智能体拉片写词配置
REMAKE_AUTO_AGENT_ENABLED = os.getenv("REMAKE_AUTO_AGENT_ENABLED", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
REMAKE_AGENT_ORCA_BIN = os.getenv("REMAKE_AGENT_ORCA_BIN", "").strip()
# 派单通道：worker（默认推荐：orca orchestration worker-start 受管 Worker，完单/失败后自动释放关窗）| launch（旧版 orca agent launch）
REMAKE_AGENT_DISPATCH_MODE = (os.getenv("REMAKE_AGENT_DISPATCH_MODE", "worker").strip().lower() or "worker")
REMAKE_AGENT_ID = os.getenv("REMAKE_AGENT_ID", "antigravity").strip() or "antigravity"
REMAKE_AGENT_WORKER_MODEL = os.getenv("REMAKE_AGENT_WORKER_MODEL", "gemini-helium").strip()
REMAKE_AGENT_WORKER_EFFORT = os.getenv("REMAKE_AGENT_WORKER_EFFORT", "medium").strip()
REMAKE_AGENT_MODEL = os.getenv("REMAKE_AGENT_MODEL", "").strip()
REMAKE_AGENT_EFFORT = os.getenv("REMAKE_AGENT_EFFORT", "").strip()
REMAKE_AGENT_SURFACE = os.getenv("REMAKE_AGENT_SURFACE", "chat").strip()
REMAKE_AGENT_WORKTREE = os.getenv("REMAKE_AGENT_WORKTREE", "").strip()
REMAKE_AGENT_BOT_NAME = os.getenv("REMAKE_AGENT_BOT_NAME", "").strip()
REMAKE_AGENT_COORDINATOR_HANDLE = os.getenv("REMAKE_AGENT_COORDINATOR_HANDLE", "").strip()
REMAKE_AGENT_RUN_ID = os.getenv("REMAKE_AGENT_RUN_ID", "").strip()
REMAKE_AGENT_WORKER_STOP_GRACE_SEC = int(os.getenv("REMAKE_AGENT_WORKER_STOP_GRACE_SEC", "20"))
REMAKE_AGENT_WORKER_MAX_CONCURRENT = max(1, int(os.getenv("REMAKE_AGENT_WORKER_MAX_CONCURRENT", "1")))
REMAKE_AGENT_WORKER_START_COOLDOWN_SEC = max(0.0, float(os.getenv("REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", "4.0")))
REMAKE_AGENT_WORKER_START_RETRIES = max(0, int(os.getenv("REMAKE_AGENT_WORKER_START_RETRIES", "2")))
REMAKE_AGENT_WORKER_RETRY_DELAY_SEC = max(0.0, float(os.getenv("REMAKE_AGENT_WORKER_RETRY_DELAY_SEC", "4.0")))
REMAKE_AGENT_TIMEOUT_SEC = int(os.getenv("REMAKE_AGENT_TIMEOUT_SEC", "1200"))
REMAKE_AGENT_QUOTA_RETRY_SEC = int(os.getenv("REMAKE_AGENT_QUOTA_RETRY_SEC", "1800"))
REMAKE_MAX_VIDEO_DURATION_SEC = float(os.getenv("REMAKE_MAX_VIDEO_DURATION_SEC", "30"))

# 局域网复刻工作台 · 成片问题反馈专属质检 Worker（成片质检员）配置
_qa_enabled_raw = os.getenv("REMAKE_QA_AGENT_ENABLED", "").strip().lower()
REMAKE_QA_AGENT_ENABLED = (
    REMAKE_AUTO_AGENT_ENABLED
    if not _qa_enabled_raw
    else _qa_enabled_raw in ("1", "true", "yes", "on")
)
REMAKE_QA_BOT_NAME = os.getenv("REMAKE_QA_BOT_NAME", "成片质检员").strip() or "成片质检员"
REMAKE_QA_WORKER_MODEL = os.getenv(
    "REMAKE_QA_WORKER_MODEL",
    REMAKE_AGENT_WORKER_MODEL or "gemini-helium",
).strip()
REMAKE_QA_WORKER_EFFORT = os.getenv(
    "REMAKE_QA_WORKER_EFFORT",
    REMAKE_AGENT_WORKER_EFFORT or "medium",
).strip()
REMAKE_QA_TIMEOUT_SEC = int(os.getenv("REMAKE_QA_TIMEOUT_SEC", "600"))

# 局域网复刻工作台 · 每日定时批量自动修复运维员（自动修复运维员）配置
_autofix_enabled_raw = os.getenv("REMAKE_AUTOFIX_ENABLED", "").strip().lower()
REMAKE_AUTOFIX_ENABLED = (
    REMAKE_AUTO_AGENT_ENABLED
    if not _autofix_enabled_raw
    else _autofix_enabled_raw in ("1", "true", "yes", "on")
)
REMAKE_AUTOFIX_BOT_NAME = os.getenv("REMAKE_AUTOFIX_BOT_NAME", "自动修复运维员").strip() or "自动修复运维员"
REMAKE_AUTOFIX_WORKER_MODEL = os.getenv("REMAKE_AUTOFIX_WORKER_MODEL", "gemini-4-carbon").strip()
REMAKE_AUTOFIX_WORKER_EFFORT = os.getenv("REMAKE_AUTOFIX_WORKER_EFFORT", "high").strip()
# 每日定时批量巡检时间（24 小时制 HH:MM，默认凌晨 02:30 错峰运行；留空则仅手动触发）
REMAKE_AUTOFIX_SCHEDULE_TIME = os.getenv("REMAKE_AUTOFIX_SCHEDULE_TIME", "02:30").strip()
REMAKE_AUTOFIX_TIMEOUT_SEC = int(os.getenv("REMAKE_AUTOFIX_TIMEOUT_SEC", "1800"))
REMAKE_AUTOFIX_AUTO_PUSH = os.getenv("REMAKE_AUTOFIX_AUTO_PUSH", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
REMAKE_AUTOFIX_AUTO_RESTART = os.getenv("REMAKE_AUTOFIX_AUTO_RESTART", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# 产品生图工坊（通过 Ego Lite 自动化操作 Google Flow Nano Banana 3 生成电商套图）
EGO_BROWSER_BIN = os.getenv("EGO_BROWSER_BIN", "").strip()
# 默认留空：每条新产品生图任务在 Google Flow 自动新建独立项目防止多产品串图；仅单任务内重试/改词重抽复用该任务自己的项目 URL
FLOW_IMAGE_PROJECT_URL = os.getenv("FLOW_IMAGE_PROJECT_URL", "").strip()
IMAGE_STUDIO_JOB_TIMEOUT_SEC = int(os.getenv("IMAGE_STUDIO_JOB_TIMEOUT_SEC", "900"))

# 历史已完成复刻任务中间切片（source_shots / generated_shots / 单帧图）自动归档保留天数（0 表示关闭自动清理，始终保留最终双母版成片与原片）
REMAKE_INTERMEDIATE_RETENTION_DAYS = max(0, int(os.getenv("REMAKE_INTERMEDIATE_RETENTION_DAYS", "7")))

# 视频配音工坊（本地 ONNX CPU 真人英文 TTS Kokoro-82M + UVR5 去人声留产品音效 + AI 看视频自动写带货对话脚本）
KOKORO_MODEL_PATH = Path(os.getenv("KOKORO_MODEL_PATH", str(MODELS_DIR / "kokoro" / "kokoro-v1.0.onnx")))
KOKORO_VOICES_PATH = Path(os.getenv("KOKORO_VOICES_PATH", str(MODELS_DIR / "kokoro" / "voices-v1.0.bin")))
UVR_VOCAL_MODEL_PATH = Path(os.getenv("UVR_VOCAL_MODEL_PATH", str(MODELS_DIR / "uvr" / "Kim_Vocal_2.onnx")))
REMAKE_DUB_BOT_NAME = os.getenv("REMAKE_DUB_BOT_NAME", "配音脚本员").strip() or "配音脚本员"
REMAKE_DUB_WORKER_MODEL = os.getenv("REMAKE_DUB_WORKER_MODEL", REMAKE_AGENT_WORKER_MODEL or "gemini-helium").strip()
REMAKE_DUB_WORKER_EFFORT = os.getenv("REMAKE_DUB_WORKER_EFFORT", REMAKE_AGENT_WORKER_EFFORT or "medium").strip()
REMAKE_DUB_SCRIPT_TIMEOUT_SEC = int(os.getenv("REMAKE_DUB_SCRIPT_TIMEOUT_SEC", "360"))

DEFAULT_CHINESE_FONT = "Hiragino Sans GB"

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
}


def ensure_base_dirs() -> None:
    """确保基础工作目录存在。"""
    for d in (
        PROJECTS_DIR,
        REMAKE_JOBS_DIR,
        IMAGE_STUDIO_DIR,
        DUBBING_JOBS_DIR,
        ASSETS_DIR,
        MODELS_DIR,
        PRODUCTS_DIR,
        BGM_DIR,
        SFX_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)
