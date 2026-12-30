"""局域网复刻任务 SQLite 状态库、目录协议与提示词方案 Schema。"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from drama_studio import config

RemakeMode = Literal["swap", "remix"]
RemakeProductAction = Literal["swap_product", "keep_ref_product", "transforming_swap"]
RemakeAudioMode = Literal["auto", "preserve_source", "product_sfx", "ai_generated"]
PlanAudioSource = Literal["generated", "source", "mix", "product_sfx"]
ShotAudioSource = Literal["inherit", "generated", "source", "mix", "product_sfx"]
ProductSfxAlign = Literal["energy_gate", "loop"]
RemakeJobStatus = Literal[
    "queued_preprocess",
    "preprocessing",
    "waiting_analysis",
    "analyzing",
    "queued_render",
    "generating",
    "compositing",
    "done",
    "failed",
]

FeedbackStatus = Literal[
    "queued_qa",
    "investigating",
    "resolved",
    "failed",
]

FeedbackCategory = Literal[
    "user_note_overload",
    "bad_product_asset",
    "bad_reference_video",
    "agent_plan_bug",
    "model_physics_limit",
    "pipeline_bug",
    "unknown",
]

FEEDBACK_CATEGORY_LABELS: dict[str, str] = {
    "user_note_overload": "用户备注过多/越界/冲突",
    "bad_product_asset": "产品图或尺寸不规范",
    "bad_reference_video": "参考原片选片不适配",
    "agent_plan_bug": "接单 AI 写词/路由失误",
    "model_physics_limit": "H3 模型物理局限/抽卡波动",
    "pipeline_bug": "切镜/合成工程缺陷",
    "unknown": "其他/待复核",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
AUDIO_OR_VIDEO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".mp4", ".mov", ".m4v", ".webm"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_usable_lan_ip(ip: str) -> bool:
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return False
    # 排除代理软件 TUN 虚拟网卡网段（如 Clash/Surge 的 198.18.0.0/15）
    if ip.startswith("198.18.") or ip.startswith("198.19."):
        return False
    return True


def get_lan_ip() -> str:
    """获取本机真实局域网 IPv4 地址（优先物理网卡，自动避开代理 TUN 虚拟网段）。"""
    # 1. 仅在 macOS 上读取 en0 / en1 物理网卡地址（避免 Windows 下 ipconfig.exe 输出 GBK 触发 PYTHONUTF8 解码异常）
    if sys.platform == "darwin":
        for iface in ("en0", "en1", "en2"):
            try:
                proc = subprocess.run(
                    ["ipconfig", "getifaddr", iface],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=1.5,
                    check=False,
                )
                ip = (proc.stdout or "").strip()
                if proc.returncode == 0 and _is_usable_lan_ip(ip):
                    return ip
            except OSError:
                break

    # 2. 跨平台回退探测默认局域网出口
    for target in (("192.168.0.1", 80), ("10.0.0.1", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            ip = sock.getsockname()[0]
            if _is_usable_lan_ip(ip):
                return ip
        except OSError:
            pass
        finally:
            sock.close()

    try:
        ip = socket.gethostbyname(socket.gethostname())
        if _is_usable_lan_ip(ip):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


class CharacterT2IPlan(BaseModel):
    """去重二创版可选的副机 t2i 主角/宠物定妆照配置。"""

    prompt: str
    output_path: str = "assets/character_clean.png"
    width: int = 1024
    height: int = 1024
    steps: int = 9
    cfg: float = 1.0
    seed: int = 0


class RemakeShotPlan(BaseModel):
    """单镜头 rv2v 生成方案（由本机 AI 分析后写入 plan.json）。"""

    shot_id: str
    source_video: str
    total_frames: int = 73
    prompt: str
    reference_images: list[str] = Field(default_factory=list)
    seed: int = 0
    steps: int = 25
    width: int = 736
    height: int = 1280
    enabled: bool = True
    audio_source: ShotAudioSource = "inherit"
    source_audio_volume: float = 1.0
    generated_audio_volume: float = 1.0
    product_sfx_volume: float = 0.90
    product_sfx_align: ProductSfxAlign = "energy_gate"


class SubtitleOverlayPlan(BaseModel):
    """TikTok 顶部英文贴字与 BGM 混音配置。"""

    enabled: bool = True
    hook_text: str = ""
    cta_text: str = ""
    cta_duration_sec: float = 2.0
    bgm_path: str = ""
    bgm_volume: float = 0.16
    native_audio_volume: float = 1.20


class RemakePlan(BaseModel):
    """完整复刻执行方案（projects/remake_jobs/<job_id>/plan.json）。"""

    job_id: str
    mode: RemakeMode = "swap"
    audio_source: PlanAudioSource = "generated"
    audio_dedupe: bool = False
    product_sfx_path: str = ""
    product_sfx_volume: float = 0.90
    product_anchor: str = ""
    character_t2i: CharacterT2IPlan | None = None
    shots: list[RemakeShotPlan] = Field(default_factory=list)
    subtitle: SubtitleOverlayPlan = Field(default_factory=SubtitleOverlayPlan)
    notes: str = ""


def _db_path() -> Path:
    config.ensure_base_dirs()
    return config.REMAKE_JOBS_DIR / "remake.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


_CACHE_LOCK = threading.Lock()
_INITIALIZED_DB_PATHS: set[str] = set()
_SESSION_USER_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_JOB_ACCESS_CACHE: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}
_JOBS_MUTATION_SEQ: int = 1


def _invalidate_auth_cache() -> None:
    with _CACHE_LOCK:
        _SESSION_USER_CACHE.clear()


def _bump_jobs_mutation_seq(clear_job_id: str | None = None) -> None:
    global _JOBS_MUTATION_SEQ
    with _CACHE_LOCK:
        _JOBS_MUTATION_SEQ += 1
        if clear_job_id:
            db_k = str(_db_path())
            _JOB_ACCESS_CACHE.pop((db_k, clear_job_id), None)
        elif len(_JOB_ACCESS_CACHE) > 1024:
            _JOB_ACCESS_CACHE.clear()


def init_remake_db() -> None:
    """初始化 SQLite 表结构（幂等，同一数据库文件仅首次执行 DDL），并在产品库为空时自动导入已有产品图。"""
    db_file = _db_path()
    db_key = f"{db_file.resolve()}|{config.PRODUCTS_DIR.resolve()}"
    if db_key in _INITIALIZED_DB_PATHS and db_file.is_file():
        return
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_jobs (
                job_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                submitter TEXT NOT NULL DEFAULT '同事',
                mode TEXT NOT NULL DEFAULT 'swap',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued_preprocess',
                progress_text TEXT NOT NULL DEFAULT '已提交，等待本机切镜...',
                error_text TEXT NOT NULL DEFAULT '',
                reference_video_rel TEXT NOT NULL DEFAULT '',
                product_image_rel TEXT NOT NULL DEFAULT '',
                contact_sheet_rel TEXT NOT NULL DEFAULT '',
                analysis_brief_rel TEXT NOT NULL DEFAULT '',
                shots_total INTEGER NOT NULL DEFAULT 0,
                shots_done INTEGER NOT NULL DEFAULT 0,
                output_clean_rel TEXT NOT NULL DEFAULT '',
                output_subtitled_rel TEXT NOT NULL DEFAULT '',
                agent_session_id TEXT NOT NULL DEFAULT '',
                owner_user_id TEXT NOT NULL DEFAULT '',
                shot_states_json TEXT NOT NULL DEFAULT '{}',
                audio_mode TEXT NOT NULL DEFAULT 'auto',
                audio_dedupe INTEGER NOT NULL DEFAULT 1,
                reference_audio_rel TEXT NOT NULL DEFAULT '',
                product_sfx_rel TEXT NOT NULL DEFAULT '',
                product_size_spec TEXT NOT NULL DEFAULT '',
                product_action TEXT NOT NULL DEFAULT 'swap_product',
                auto_dubbing INTEGER NOT NULL DEFAULT 0,
                auto_dub_bg_mode TEXT NOT NULL DEFAULT 'keep_all',
                auto_dub_style TEXT NOT NULL DEFAULT 'solo_hook',
                auto_dub_auto_script INTEGER NOT NULL DEFAULT 1,
                linked_dub_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(remake_jobs)").fetchall()}
        if "agent_session_id" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN agent_session_id TEXT NOT NULL DEFAULT ''")
        if "owner_user_id" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT ''")
        if "shot_states_json" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN shot_states_json TEXT NOT NULL DEFAULT '{}'")
        if "audio_mode" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN audio_mode TEXT NOT NULL DEFAULT 'auto'")
        if "audio_dedupe" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN audio_dedupe INTEGER NOT NULL DEFAULT 1")
        if "reference_audio_rel" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN reference_audio_rel TEXT NOT NULL DEFAULT ''")
        if "product_sfx_rel" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN product_sfx_rel TEXT NOT NULL DEFAULT ''")
        if "product_size_spec" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN product_size_spec TEXT NOT NULL DEFAULT ''")
        if "product_action" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN product_action TEXT NOT NULL DEFAULT 'swap_product'")
        if "auto_dubbing" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN auto_dubbing INTEGER NOT NULL DEFAULT 0")
        if "auto_dub_bg_mode" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN auto_dub_bg_mode TEXT NOT NULL DEFAULT 'keep_all'")
        if "auto_dub_style" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN auto_dub_style TEXT NOT NULL DEFAULT 'solo_hook'")
        if "auto_dub_auto_script" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN auto_dub_auto_script INTEGER NOT NULL DEFAULT 1")
        if "linked_dub_id" not in cols:
            conn.execute("ALTER TABLE remake_jobs ADD COLUMN linked_dub_id TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_jobs_owner ON remake_jobs(owner_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_jobs_created ON remake_jobs(created_at DESC)")
        conn.execute("DROP INDEX IF EXISTS idx_remake_jobs_status_created")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_jobs_status_fifo ON remake_jobs(status, created_at ASC)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_users (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_sessions (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_sessions_user ON remake_sessions(user_id)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_products (
                product_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL,
                sfx_filename TEXT NOT NULL DEFAULT '',
                sfx_label TEXT NOT NULL DEFAULT '',
                sfx_duration_sec REAL NOT NULL DEFAULT 0.0,
                size_spec TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        prod_cols = {row["name"] for row in conn.execute("PRAGMA table_info(remake_products)").fetchall()}
        if "sfx_filename" not in prod_cols:
            conn.execute("ALTER TABLE remake_products ADD COLUMN sfx_filename TEXT NOT NULL DEFAULT ''")
        if "sfx_label" not in prod_cols:
            conn.execute("ALTER TABLE remake_products ADD COLUMN sfx_label TEXT NOT NULL DEFAULT ''")
        if "sfx_duration_sec" not in prod_cols:
            conn.execute("ALTER TABLE remake_products ADD COLUMN sfx_duration_sec REAL NOT NULL DEFAULT 0.0")
        if "size_spec" not in prod_cols:
            conn.execute("ALTER TABLE remake_products ADD COLUMN size_spec TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_feedbacks (
                feedback_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                job_title TEXT NOT NULL DEFAULT '',
                owner_user_id TEXT NOT NULL DEFAULT '',
                submitter TEXT NOT NULL DEFAULT '同事',
                issue_tags_json TEXT NOT NULL DEFAULT '[]',
                user_description TEXT NOT NULL DEFAULT '',
                affected_shots TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued_qa',
                progress_text TEXT NOT NULL DEFAULT '已提交，等待成片质检员排查...',
                error_text TEXT NOT NULL DEFAULT '',
                qa_session_id TEXT NOT NULL DEFAULT '',
                output_sheet_rel TEXT NOT NULL DEFAULT '',
                qa_brief_rel TEXT NOT NULL DEFAULT '',
                root_cause_category TEXT NOT NULL DEFAULT '',
                root_cause_confidence TEXT NOT NULL DEFAULT '',
                is_user_prompt_issue INTEGER NOT NULL DEFAULT 0,
                needs_code_fix INTEGER NOT NULL DEFAULT 0,
                diagnosis_summary TEXT NOT NULL DEFAULT '',
                evidence_detail TEXT NOT NULL DEFAULT '',
                actionable_advice TEXT NOT NULL DEFAULT '',
                is_fixed INTEGER NOT NULL DEFAULT 0,
                fix_summary TEXT NOT NULL DEFAULT '',
                fix_commit TEXT NOT NULL DEFAULT '',
                fixed_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        fb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(remake_feedbacks)").fetchall()}
        if "is_fixed" not in fb_cols:
            conn.execute("ALTER TABLE remake_feedbacks ADD COLUMN is_fixed INTEGER NOT NULL DEFAULT 0")
        if "fix_summary" not in fb_cols:
            conn.execute("ALTER TABLE remake_feedbacks ADD COLUMN fix_summary TEXT NOT NULL DEFAULT ''")
        if "fix_commit" not in fb_cols:
            conn.execute("ALTER TABLE remake_feedbacks ADD COLUMN fix_commit TEXT NOT NULL DEFAULT ''")
        if "fixed_at" not in fb_cols:
            conn.execute("ALTER TABLE remake_feedbacks ADD COLUMN fixed_at TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_feedbacks_owner ON remake_feedbacks(owner_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_feedbacks_job ON remake_feedbacks(job_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_feedbacks_status ON remake_feedbacks(status)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_autofix_runs (
                run_id TEXT PRIMARY KEY,
                trigger_source TEXT NOT NULL DEFAULT 'schedule',
                status TEXT NOT NULL DEFAULT 'running',
                target_feedback_ids_json TEXT NOT NULL DEFAULT '[]',
                fixed_feedback_ids_json TEXT NOT NULL DEFAULT '[]',
                session_id TEXT NOT NULL DEFAULT '',
                commit_sha TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                error_text TEXT NOT NULL DEFAULT '',
                brief_rel TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_remake_autofix_status ON remake_autofix_runs(status)")
        conn.commit()
    _seed_initial_products_once()
    _INITIALIZED_DB_PATHS.add(db_key)


_LEGACY_FRIENDLY_NAMES: dict[str, tuple[str, str]] = {
    "product_A_saucer_ball_blue_6led": ("蓝色6灯飞碟球", "宠物玩具"),
    "product_A_saucer_ball_red_3led": ("红色3灯飞碟球", "宠物玩具"),
    "product_B_jumping_ball_orange": ("橙色智能跳跳球", "宠物玩具"),
    "product_B_jumping_ball_scene": ("智能跳跳球场景图", "宠物玩具"),
}


def _seed_initial_products_once() -> None:
    """首次初始化时，把历史目录里的产品图迁入产品库并赋予可读中文名（仅执行一次，绝不自我复制）。"""
    with _connect() as conn:
        seeded = conn.execute(
            "SELECT value FROM remake_meta WHERE key = 'products_seeded'"
        ).fetchone()
        if seeded is not None:
            return
        now = utc_now_iso()
        prod_dir_resolved = config.PRODUCTS_DIR.resolve()
        sources = [config.PRODUCTS_DIR, config.LEGACY_PRODUCTS_DIR]
        seen_names: set[str] = set()
        managed_pat = re.compile(r"^prod_[0-9a-f]{8}$")
        for folder in sources:
            if not folder.exists() or not folder.is_dir():
                continue
            in_products_dir = folder.resolve() == prod_dir_resolved
            for p in sorted(folder.iterdir()):
                if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                    continue
                if in_products_dir and managed_pat.match(p.stem):
                    # 跳过已由其他数据库或历史记录托管的 prod_xxxxxxxx 文件，彻底杜绝指数级自我复制
                    continue
                if p.stem in seen_names:
                    continue
                seen_names.add(p.stem)
                pid = f"prod_{uuid.uuid4().hex[:8]}"
                ext = p.suffix.lower()
                if in_products_dir:
                    # 已在 PRODUCTS_DIR 内的手工素材直接原地纳管，不做额外拷贝
                    dest_name = p.name
                else:
                    dest_name = f"{pid}{ext}"
                    dest = config.PRODUCTS_DIR / dest_name
                    shutil.copy2(p, dest)
                friendly_name, category = _LEGACY_FRIENDLY_NAMES.get(p.stem, (p.stem, ""))
                conn.execute(
                    """
                    INSERT INTO remake_products (product_id, name, category, filename, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (pid, friendly_name, category, dest_name, now, now),
                )
        conn.execute(
            "INSERT OR REPLACE INTO remake_meta (key, value) VALUES ('products_seeded', '1')"
        )
        conn.commit()


def _hash_password(password: str, salt: str | None = None) -> str:
    salt_hex = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_hex.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256${salt_hex}${dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    parts = (stored_hash or "").split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    expected = _hash_password(password, salt=parts[1])
    return hmac.compare_digest(expected, stored_hash)


def _normalize_username(username: str) -> str:
    clean = (username or "").strip().lower()
    if len(clean) < 2 or len(clean) > 32:
        raise ValueError("账号长度需在 2～32 个字符之间。")
    if any(ch.isspace() for ch in clean):
        raise ValueError("账号不能包含空格。")
    return clean


def _validate_password(password: str) -> str:
    if not password or len(password) < 4:
        raise ValueError("密码至少需要 4 位字符。")
    if len(password) > 128:
        raise ValueError("密码过长。")
    return password


def _user_row_to_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d.pop("password_hash", None)
    d["is_active"] = bool(d.get("is_active", 1))
    return d


def count_users() -> int:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM remake_users").fetchone()
    return int(row["cnt"]) if row else 0


def get_user(user_id: str) -> dict[str, Any]:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM remake_users WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到员工账号: {user_id}")
    return _user_row_to_public(row)


def register_user(
    username: str,
    password: str,
    display_name: str = "",
    role: Literal["admin", "member"] | None = None,
) -> dict[str, Any]:
    """注册新员工账号；若库内尚无账号且未指定角色，首名注册者自动成为管理员。"""
    init_remake_db()
    norm_user = _normalize_username(username)
    valid_pw = _validate_password(password)
    clean_display = (display_name or "").strip()[:24] or (username or "").strip()[:24]
    pw_hash = _hash_password(valid_pw)
    now = utc_now_iso()
    uid = f"usr_{uuid.uuid4().hex[:10]}"

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT 1 FROM remake_users WHERE username = ?", (norm_user,)
        ).fetchone()
        if exists is not None:
            conn.rollback()
            raise ValueError("该账号已被注册，请换一个账号或直接登录。")
        if role in ("admin", "member"):
            assigned_role = role
        else:
            total = int(conn.execute("SELECT COUNT(*) FROM remake_users").fetchone()[0])
            assigned_role = "admin" if total == 0 else "member"
        conn.execute(
            """
            INSERT INTO remake_users (user_id, username, display_name, password_hash, role, is_active, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (uid, norm_user, clean_display, pw_hash, assigned_role, now, now),
        )
        conn.commit()
    return get_user(uid)


def authenticate_user(username: str, password: str) -> dict[str, Any]:
    """校验员工用户名与密码，返回脱敏后的员工信息。"""
    init_remake_db()
    clean = (username or "").strip().lower()
    if not clean or not password:
        raise ValueError("请输入账号和密码。")
    with _connect() as conn:
        row = conn.execute("SELECT * FROM remake_users WHERE username = ?", (clean,)).fetchone()
    if row is None or not _verify_password(password, str(row["password_hash"])):
        raise ValueError("账号或密码错误。")
    if not bool(row["is_active"]):
        raise ValueError("该账号已被停用，请联系管理员。")
    return _user_row_to_public(row)


def create_session(user_id: str, ttl_days: int = 30) -> str:
    """为已认证员工签发随机 Session Token 并持久化到 SQLite。"""
    init_remake_db()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    exp_iso = (now_dt + timedelta(days=max(1, ttl_days))).isoformat(timespec="seconds")
    token = secrets.token_urlsafe(32)
    with _connect() as conn:
        conn.execute("DELETE FROM remake_sessions WHERE expires_at <= ?", (now_iso,))
        conn.execute(
            "INSERT INTO remake_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user_id, now_iso, exp_iso),
        )
        conn.commit()
    _invalidate_auth_cache()
    return token


def get_user_by_session(token: str) -> dict[str, Any] | None:
    """根据 Cookie 中的 Session Token 获取当前登录且启用中的员工信息（带 10s 进程内高频媒体鉴权缓存）。"""
    if not token:
        return None
    init_remake_db()
    cache_key = (str(_db_path()), token)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        hit = _SESSION_USER_CACHE.get(cache_key)
        if hit is not None and hit[0] > now_mono:
            return dict(hit[1]) if hit[1] is not None else None

    now_iso = utc_now_iso()
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT u.*
            FROM remake_sessions s
            JOIN remake_users u ON u.user_id = s.user_id
            WHERE s.token = ? AND s.expires_at > ? AND u.is_active = 1
            """,
            (token, now_iso),
        ).fetchone()
    pub = _user_row_to_public(row) if row is not None else None
    with _CACHE_LOCK:
        if len(_SESSION_USER_CACHE) > 256:
            _SESSION_USER_CACHE.clear()
        _SESSION_USER_CACHE[cache_key] = (now_mono + 10.0, dict(pub) if pub is not None else None)
    return pub


def delete_session(token: str) -> None:
    if not token:
        return
    init_remake_db()
    with _connect() as conn:
        conn.execute("DELETE FROM remake_sessions WHERE token = ?", (token,))
        conn.commit()
    _invalidate_auth_cache()


def cleanup_expired_sessions() -> int:
    """定期清理已过期的登录会话记录，保持 remake_sessions 表轻量。"""
    init_remake_db()
    now_iso = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute("DELETE FROM remake_sessions WHERE expires_at <= ?", (now_iso,))
        conn.commit()
        removed = cur.rowcount
    if removed:
        _invalidate_auth_cache()
    return removed


def list_users() -> list[dict[str, Any]]:
    """列出全部员工账号及各自提交任务数（供管理员管理面板使用）。"""
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT u.*, COUNT(j.job_id) AS job_count
            FROM remake_users u
            LEFT JOIN remake_jobs j ON j.owner_user_id = u.user_id
            GROUP BY u.user_id
            ORDER BY CASE WHEN u.role = 'admin' THEN 0 ELSE 1 END, u.created_at ASC
            """
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = _user_row_to_public(r)
        d["job_count"] = int(d.get("job_count", 0))
        out.append(d)
    return out


def update_user_by_admin(
    user_id: str,
    *,
    display_name: str | None = None,
    role: Literal["admin", "member"] | None = None,
    is_active: bool | None = None,
    new_password: str | None = None,
) -> dict[str, Any]:
    """管理员更新员工姓名、角色、启停状态或重置密码。"""
    target = get_user(user_id)
    new_display = target["display_name"] if display_name is None else (display_name.strip()[:24] or target["username"])
    new_role = target["role"] if role is None else ("admin" if role == "admin" else "member")
    new_active = target["is_active"] if is_active is None else bool(is_active)

    now = utc_now_iso()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # 防止把最后一个启用中的管理员降级或停用
        if target["role"] == "admin" and (new_role != "admin" or not new_active):
            other_admins = int(
                conn.execute(
                    "SELECT COUNT(*) FROM remake_users WHERE role = 'admin' AND is_active = 1 AND user_id != ?",
                    (user_id,),
                ).fetchone()[0]
            )
            if other_admins == 0:
                conn.rollback()
                raise ValueError("系统至少需要保留 1 名启用中的管理员，不能停用或降级最后一个管理员。")

        if new_password is not None and new_password != "":
            pw_hash = _hash_password(_validate_password(new_password))
            conn.execute(
                """
                UPDATE remake_users
                SET display_name = ?, role = ?, is_active = ?, password_hash = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (new_display, new_role, 1 if new_active else 0, pw_hash, now, user_id),
            )
            conn.execute("DELETE FROM remake_sessions WHERE user_id = ?", (user_id,))
        else:
            conn.execute(
                """
                UPDATE remake_users
                SET display_name = ?, role = ?, is_active = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (new_display, new_role, 1 if new_active else 0, now, user_id),
            )
            if not new_active:
                conn.execute("DELETE FROM remake_sessions WHERE user_id = ?", (user_id,))
        conn.commit()
    _invalidate_auth_cache()
    return get_user(user_id)


def update_own_profile(
    user_id: str,
    *,
    display_name: str | None = None,
    old_password: str = "",
    new_password: str = "",
) -> dict[str, Any]:
    """员工修改自己的姓名或密码。"""
    init_remake_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM remake_users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise FileNotFoundError("找不到当前员工账号。")
        new_display = row["display_name"]
        if display_name is not None:
            cleaned = display_name.strip()[:24]
            if not cleaned:
                raise ValueError("姓名不能为空。")
            new_display = cleaned
        pw_hash = row["password_hash"]
        if new_password:
            if not _verify_password(old_password, str(pw_hash)):
                raise ValueError("原密码不正确。")
            pw_hash = _hash_password(_validate_password(new_password))
        conn.execute(
            "UPDATE remake_users SET display_name = ?, password_hash = ?, updated_at = ? WHERE user_id = ?",
            (new_display, pw_hash, utc_now_iso(), user_id),
        )
        conn.commit()
    _invalidate_auth_cache()
    return get_user(user_id)


def _product_sfx_dir() -> Path:
    d = config.PRODUCTS_DIR / "sfx"
    d.mkdir(parents=True, exist_ok=True)
    return d


def normalize_audio_to_wav(src: Path, dst: Path, max_sec: float = 45.0) -> float:
    """用 FFmpeg 将任意音频或短视频中的音轨归一化导出为 44.1kHz 立体声 16-bit WAV，返回时长（秒）。"""
    import wave

    if not src.exists() or not src.is_file():
        raise ValueError("找不到上传的音频/视频文件。")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp.wav")
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src),
        "-vn",
        "-t",
        f"{max(1.0, float(max_sec)):.2f}",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-c:a",
        "pcm_s16le",
        str(tmp),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size <= 64:
        tmp.unlink(missing_ok=True)
        raise ValueError("无法从该文件中提取有效音轨，请上传包含声音的 WAV/MP3/M4A/MP4 文件。")
    try:
        with wave.open(str(tmp), "rb") as wf:
            frames = wf.getnframes()
            sr = wf.getframerate() or 44100
        dur = round(frames / float(sr), 2)
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"音频解码校验失败：{exc}") from exc
    if dur < 0.15:
        tmp.unlink(missing_ok=True)
        raise ValueError("提取到的音频过短（不足 0.15 秒），请上传完整的产品专属音效。")
    tmp.replace(dst)
    return dur


def _infer_product_canvas_occupancy(size_spec: str) -> float:
    """根据产品真实尺寸锚点推导 1024x1024 棚拍参考图的主体占比（小件适当缩小留足白边，抑制 H3 放大偏差）。"""
    text = (size_spec or "").strip().lower()
    if not text:
        return 0.72

    dims_cm: list[float] = []
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(mm|毫米|cm|厘米)", text):
        try:
            val = float(m.group(1))
        except ValueError:
            continue
        unit = m.group(2)
        if unit in ("mm", "毫米"):
            val /= 10.0
        if 0.2 <= val <= 300.0:
            dims_cm.append(val)

    if dims_cm:
        max_cm = max(dims_cm)
        if max_cm <= 7.0:
            return 0.50
        if max_cm <= 12.0:
            return 0.60
        return 0.72

    small_keywords = ("乒乓球", "核桃", "硬币", "拇指", "掌心", "迷你", "mini", "ping pong", "golf")
    if any(kw in text for kw in small_keywords):
        return 0.52
    return 0.72


def _detect_uniform_light_studio_bg(rgb: Any) -> tuple[int, int, int] | None:
    """检测不透明 RGB 产品图是否为均匀浅色/纯白棚拍底（采样四角小块，避免误裁实景图）。"""
    import numpy as np

    arr = np.asarray(rgb, dtype=np.uint8)
    if arr.ndim != 3 or arr.shape[2] != 3:
        return None
    h, w, _ = arr.shape
    if h < 32 or w < 32:
        return None
    patch = max(4, min(12, h // 20, w // 20))
    corners = [
        arr[:patch, :patch].reshape(-1, 3),
        arr[:patch, -patch:].reshape(-1, 3),
        arr[-patch:, :patch].reshape(-1, 3),
        arr[-patch:, -patch:].reshape(-1, 3),
    ]
    medians = [np.median(c, axis=0) for c in corners]
    for med in medians:
        if float(np.min(med)) < 225.0:
            return None
    stacked = np.stack(medians, axis=0)
    if float(np.max(np.ptp(stacked, axis=0))) > 18.0:
        return None
    mean_bg = np.round(np.mean(stacked, axis=0)).astype(int)
    return (int(mean_bg[0]), int(mean_bg[1]), int(mean_bg[2]))


def normalize_product_reference_image(src: Path, dst: Path, *, size_spec: str = "") -> Path:
    """标准化产品参考图：
    1. 自动修正 EXIF 旋转；
    2. 透明底 RGBA 转浅灰棚拍底并按尺寸锚点留白居中；
    3. 均匀白底/浅灰底紧贴构图 RGB 图按尺寸锚点自动补足棚拍留白（小件 50%~60% 占比），避免 H3 误将小件放大。
    """
    try:
        import numpy as np
        from PIL import Image, ImageOps

        target_occ = _infer_product_canvas_occupancy(size_spec)
        canvas_size = 1024
        max_side = int(round(canvas_size * target_occ))

        with Image.open(src) as raw:
            im = ImageOps.exif_transpose(raw)
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            if has_alpha:
                rgba = im.convert("RGBA")
                alpha = rgba.getchannel("A")
                bbox = alpha.getbbox()
                if bbox:
                    rgba = rgba.crop(bbox)
                w, h = rgba.size
                if w > 0 and h > 0:
                    scale = min(max_side / float(w), max_side / float(h))
                    nw = max(1, int(round(w * scale)))
                    nh = max(1, int(round(h * scale)))
                    rgba = rgba.resize((nw, nh), Image.Resampling.LANCZOS)
                bg = Image.new("RGBA", (canvas_size, canvas_size), (244, 244, 244, 255))
                ox = (canvas_size - rgba.width) // 2
                oy = (canvas_size - rgba.height) // 2
                bg.alpha_composite(rgba, (ox, oy))
                out_rgb = bg.convert("RGB")
                dst.parent.mkdir(parents=True, exist_ok=True)
                out_rgb.save(dst, format="PNG")
                return dst

            rgb = im.convert("RGB")
            bg_color = _detect_uniform_light_studio_bg(rgb)
            if bg_color is not None:
                arr = np.asarray(rgb, dtype=np.int16)
                bg_vec = np.array(bg_color, dtype=np.int16)
                diff = np.max(np.abs(arr - bg_vec), axis=2)
                fg_mask = diff > 18
                ys, xs = np.where(fg_mask)
                h0, w0 = arr.shape[:2]
                if ys.size >= 16:
                    x0, x1 = int(xs.min()), int(xs.max()) + 1
                    y0, y1 = int(ys.min()), int(ys.max()) + 1
                    fg_w = x1 - x0
                    fg_h = y1 - y0
                    cur_occ = max(fg_w / float(w0), fg_h / float(h0))
                    aspect_gap = abs((w0 / float(h0)) - 1.0)
                    # 主体占满画面过高或画布非正方时，统一归一化到 1024x1024 并补足尺寸留白
                    if (0.03 <= cur_occ <= 0.999) and (cur_occ > target_occ + 0.04 or aspect_gap > 0.15):
                        pad_px = max(2, int(round(max(fg_w, fg_h) * 0.015)))
                        cx0 = max(0, x0 - pad_px)
                        cy0 = max(0, y0 - pad_px)
                        cx1 = min(w0, x1 + pad_px)
                        cy1 = min(h0, y1 + pad_px)
                        cropped = rgb.crop((cx0, cy0, cx1, cy1))
                        cw, ch = cropped.size
                        scale = min(max_side / float(cw), max_side / float(ch))
                        nw = max(1, int(round(cw * scale)))
                        nh = max(1, int(round(ch * scale)))
                        resized = cropped.resize((nw, nh), Image.Resampling.LANCZOS)
                        canvas = Image.new("RGB", (canvas_size, canvas_size), bg_color)
                        ox = (canvas_size - nw) // 2
                        oy = (canvas_size - nh) // 2
                        canvas.paste(resized, (ox, oy))
                        rgb = canvas

            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.suffix.lower() in (".jpg", ".jpeg"):
                rgb.save(dst, format="JPEG", quality=95)
            else:
                rgb.save(dst, format="PNG")
            return dst
    except Exception:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return dst


def _product_row_to_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    sfx_fn = str(d.get("sfx_filename") or "").strip()
    has_sfx = bool(sfx_fn and (_product_sfx_dir() / sfx_fn).is_file())
    d["sfx_filename"] = sfx_fn if has_sfx else ""
    d["sfx_label"] = str(d.get("sfx_label") or "").strip() if has_sfx else ""
    d["sfx_duration_sec"] = round(float(d.get("sfx_duration_sec") or 0.0), 2) if has_sfx else 0.0
    d["has_sfx"] = has_sfx
    d["size_spec"] = str(d.get("size_spec") or "").strip()
    return d


def list_products() -> list[dict[str, Any]]:
    """列出产品库全部产品（按创建时间倒序）。"""
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM remake_products ORDER BY created_at DESC"
        ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        d = _product_row_to_public(r)
        if (config.PRODUCTS_DIR / d["filename"]).exists():
            items.append(d)
    return items


def get_product(product_id: str) -> dict[str, Any]:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM remake_products WHERE product_id = ?", (product_id,)
        ).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到产品: {product_id}")
    return _product_row_to_public(row)


def resolve_product_image(product_id: str) -> Path | None:
    try:
        item = get_product(product_id)
    except FileNotFoundError:
        return None
    target = (config.PRODUCTS_DIR / item["filename"]).resolve()
    if config.PRODUCTS_DIR.resolve() not in target.parents or not target.is_file():
        return None
    return target


def resolve_product_sfx(product_id: str) -> Path | None:
    try:
        item = get_product(product_id)
    except FileNotFoundError:
        return None
    sfx_fn = str(item.get("sfx_filename") or "").strip()
    if not sfx_fn:
        return None
    sfx_dir = _product_sfx_dir().resolve()
    target = (sfx_dir / sfx_fn).resolve()
    if sfx_dir not in target.parents or not target.is_file():
        return None
    return target


def set_product_sfx(
    product_id: str,
    audio_src: Path,
    label: str = "",
) -> dict[str, Any]:
    """为产品库中的产品绑定或替换专属纯净音效（自动归一化为 44.1kHz stereo WAV）。"""
    item = get_product(product_id)
    sfx_name = f"{product_id}_sfx.wav"
    dst = _product_sfx_dir() / sfx_name
    dur = normalize_audio_to_wav(audio_src, dst)
    clean_label = (label or "").strip()[:40] or f"{item['name']} 专属音效"
    with _connect() as conn:
        conn.execute(
            """
            UPDATE remake_products
            SET sfx_filename = ?, sfx_label = ?, sfx_duration_sec = ?, updated_at = ?
            WHERE product_id = ?
            """,
            (sfx_name, clean_label, dur, utc_now_iso(), product_id),
        )
        conn.commit()
    return get_product(product_id)


def clear_product_sfx(product_id: str) -> dict[str, Any]:
    """清除产品库中绑定的专属音效。"""
    item = get_product(product_id)
    old_fn = str(item.get("sfx_filename") or "").strip()
    with _connect() as conn:
        conn.execute(
            """
            UPDATE remake_products
            SET sfx_filename = '', sfx_label = '', sfx_duration_sec = 0.0, updated_at = ?
            WHERE product_id = ?
            """,
            (utc_now_iso(), product_id),
        )
        conn.commit()
    if old_fn:
        old_p = (_product_sfx_dir() / old_fn).resolve()
        if _product_sfx_dir().resolve() in old_p.parents and old_p.exists():
            old_p.unlink(missing_ok=True)
    return get_product(product_id)


def create_product(
    image_src: Path,
    name: str,
    category: str = "",
    sfx_src: Path | None = None,
    sfx_label: str = "",
    size_spec: str = "",
) -> dict[str, Any]:
    """新增一个产品到公司共享产品库（支持记录真实尺寸比例与可选专属音效）。"""
    init_remake_db()
    clean_name = (name or "").strip()[:40]
    if not clean_name:
        raise ValueError("请填写产品名称。")
    clean_size = (size_spec or "").strip()[:80]
    ext = image_src.suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ".png"
    pid = f"prod_{uuid.uuid4().hex[:8]}"
    dest_name = f"{pid}{ext}"
    shutil.copy2(image_src, config.PRODUCTS_DIR / dest_name)

    sfx_name = ""
    sfx_dur = 0.0
    clean_sfx_label = ""
    if sfx_src is not None and sfx_src.exists():
        sfx_name = f"{pid}_sfx.wav"
        sfx_dur = normalize_audio_to_wav(sfx_src, _product_sfx_dir() / sfx_name)
        clean_sfx_label = (sfx_label or "").strip()[:40] or f"{clean_name} 专属音效"

    now = utc_now_iso()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO remake_products (
                product_id, name, category, filename, sfx_filename, sfx_label, sfx_duration_sec, size_spec, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, clean_name, (category or "").strip()[:24], dest_name, sfx_name, clean_sfx_label, sfx_dur, clean_size, now, now),
        )
        conn.commit()
    return get_product(pid)


def update_product(
    product_id: str,
    name: str | None = None,
    category: str | None = None,
    size_spec: str | None = None,
) -> dict[str, Any]:
    """修改产品库中的名称、分类或真实尺寸说明。"""
    item = get_product(product_id)
    new_name = item["name"] if name is None else name.strip()[:40]
    if not new_name:
        raise ValueError("产品名称不能为空。")
    new_cat = item["category"] if category is None else category.strip()[:24]
    new_size = item.get("size_spec", "") if size_spec is None else size_spec.strip()[:80]
    with _connect() as conn:
        conn.execute(
            "UPDATE remake_products SET name = ?, category = ?, size_spec = ?, updated_at = ? WHERE product_id = ?",
            (new_name, new_cat, new_size, utc_now_iso(), product_id),
        )
        conn.commit()
    return get_product(product_id)


def delete_product(product_id: str) -> None:
    """从产品库删除产品（不影响已提交的历史复刻任务）。"""
    item = get_product(product_id)
    with _connect() as conn:
        conn.execute("DELETE FROM remake_products WHERE product_id = ?", (product_id,))
        conn.commit()
    img = (config.PRODUCTS_DIR / item["filename"]).resolve()
    if config.PRODUCTS_DIR.resolve() in img.parents and img.exists():
        img.unlink(missing_ok=True)
    sfx_fn = str(item.get("sfx_filename") or "").strip()
    if sfx_fn:
        sfx_p = (_product_sfx_dir() / sfx_fn).resolve()
        if _product_sfx_dir().resolve() in sfx_p.parents and sfx_p.exists():
            sfx_p.unlink(missing_ok=True)


def remake_job_dir(job_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    if not safe_id:
        raise ValueError(f"非法任务 ID: {job_id}")
    return config.REMAKE_JOBS_DIR / safe_id


def ensure_remake_job_dirs(job_id: str) -> Path:
    root = remake_job_dir(job_id)
    for sub in ("input", "source_shots", "frames", "audio", "assets", "generated_shots", "output"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    root = remake_job_dir(d["job_id"])
    d["has_plan"] = (root / "plan.json").exists()
    d["audio_mode"] = d.get("audio_mode") or "auto"
    d["audio_dedupe"] = bool(d.get("audio_dedupe", 1))
    d["reference_audio_rel"] = d.get("reference_audio_rel") or ""
    d["product_sfx_rel"] = d.get("product_sfx_rel") or ""
    d["product_size_spec"] = str(d.get("product_size_spec") or "").strip()
    raw_pa = str(d.get("product_action") or "swap_product").strip()
    d["product_action"] = raw_pa if raw_pa in ("swap_product", "keep_ref_product", "transforming_swap") else "swap_product"
    d["auto_dubbing"] = bool(d.get("auto_dubbing", 0))
    d["auto_dub_bg_mode"] = str(d.get("auto_dub_bg_mode") or "keep_all")
    d["auto_dub_style"] = str(d.get("auto_dub_style") or "solo_hook")
    d["auto_dub_auto_script"] = bool(d.get("auto_dub_auto_script", 1))
    d["linked_dub_id"] = str(d.get("linked_dub_id") or "").strip()
    raw_states = d.pop("shot_states_json", "{}") or "{}"
    try:
        parsed_states = json.loads(raw_states)
        d["shot_states"] = parsed_states if isinstance(parsed_states, dict) else {}
    except json.JSONDecodeError:
        d["shot_states"] = {}
    return d


def list_product_presets() -> list[dict[str, str]]:
    """扫描团队共享产品图库（assets/products 与 tk带货视频/产品原图）。"""
    config.ensure_base_dirs()
    presets: list[dict[str, str]] = []
    sources: list[tuple[str, Path]] = [
        ("shared", config.PRODUCTS_DIR),
        ("legacy", config.LEGACY_PRODUCTS_DIR),
    ]
    seen_ids: set[str] = set()
    for prefix, folder in sources:
        if not folder.exists() or not folder.is_dir():
            continue
        for p in sorted(folder.iterdir()):
            if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                continue
            preset_id = f"{prefix}:{p.name}"
            if preset_id in seen_ids:
                continue
            seen_ids.add(preset_id)
            presets.append(
                {
                    "id": preset_id,
                    "name": p.stem,
                    "filename": p.name,
                    "source": prefix,
                }
            )
    return presets


def resolve_product_preset(preset_id: str) -> Path | None:
    """将 preset_id 安全解析为本地产品图路径，防路径穿越。"""
    if ":" not in preset_id:
        return None
    prefix, filename = preset_id.split(":", 1)
    if "/" in filename or "\\" in filename or ".." in filename:
        return None
    folder = config.PRODUCTS_DIR if prefix == "shared" else (
        config.LEGACY_PRODUCTS_DIR if prefix == "legacy" else None
    )
    if folder is None or not folder.exists():
        return None
    target = (folder / filename).resolve()
    if folder.resolve() not in target.parents or not target.is_file():
        return None
    if target.suffix.lower() not in IMAGE_EXTS:
        return None
    return target


def create_remake_job(
    reference_video_src: Path,
    product_image_src: Path | None = None,
    title: str = "",
    submitter: str = "同事",
    mode: RemakeMode = "swap",
    note: str = "",
    save_to_product_library: bool = False,
    owner_user_id: str = "",
    audio_mode: RemakeAudioMode = "auto",
    audio_dedupe: bool = True,
    product_sfx_src: Path | None = None,
    product_size_spec: str = "",
    product_action: RemakeProductAction = "swap_product",
    auto_dubbing: bool = False,
    auto_dub_bg_mode: str = "keep_all",
    auto_dub_style: str = "solo_hook",
    auto_dub_auto_script: bool = True,
) -> dict[str, Any]:
    """创建一条新的复刻任务，复制输入素材（自动标准化透明底产品图，含可选专属音效、尺寸锚点与显式产品处理方式）并写入 SQLite 队列。"""
    init_remake_db()
    clean_product_action: RemakeProductAction = (
        product_action if product_action in ("swap_product", "keep_ref_product", "transforming_swap") else "swap_product"
    )
    if clean_product_action != "keep_ref_product" and product_image_src is None:
        raise ValueError("请选择产品或上传一张产品图（若不换产品，请切换为「沿用原片产品」模式）。")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"rm_{ts}_{uuid.uuid4().hex[:6]}"
    root = ensure_remake_job_dirs(job_id)

    ref_ext = reference_video_src.suffix.lower() or ".mp4"
    ref_dest = root / "input" / f"reference{ref_ext}"
    shutil.copy2(reference_video_src, ref_dest)

    clean_size_spec = (product_size_spec or "").strip()[:80]
    product_image_rel = ""
    if product_image_src is not None and product_image_src.exists():
        prod_ext = product_image_src.suffix.lower() or ".png"
        prod_dest = root / "input" / f"product{prod_ext}"
        shutil.copy2(product_image_src, prod_dest)
        product_image_rel = f"input/{prod_dest.name}"
        # 同步输出标准化 RGB 参考图到 assets/product_clean.<ext>（自动适配透明底与白底紧贴图，按真实尺寸留白）
        clean_ext = ".png" if prod_ext in (".png", ".webp") else prod_ext
        clean_dest = root / "assets" / f"product_clean{clean_ext}"
        normalize_product_reference_image(product_image_src, clean_dest, size_spec=clean_size_spec)

        if save_to_product_library:
            safe_stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", product_image_src.stem).strip("_") or f"prod_{uuid.uuid4().hex[:6]}"
            lib_dest = config.PRODUCTS_DIR / f"{safe_stem}{prod_ext}"
            if not lib_dest.exists():
                shutil.copy2(product_image_src, lib_dest)

    product_sfx_rel = ""
    if product_sfx_src is not None and product_sfx_src.exists():
        sfx_dest = root / "assets" / "product_sfx.wav"
        if product_sfx_src.suffix.lower() == ".wav":
            shutil.copy2(product_sfx_src, sfx_dest)
        else:
            normalize_audio_to_wav(product_sfx_src, sfx_dest)
        product_sfx_rel = "assets/product_sfx.wav"

    clean_title = (title or "").strip() or reference_video_src.stem[:40] or f"复刻任务 {job_id}"
    clean_submitter = (submitter or "").strip()[:24] or "同事"
    clean_mode: RemakeMode = "remix" if mode == "remix" else "swap"
    clean_audio_mode: RemakeAudioMode = (
        audio_mode if audio_mode in ("auto", "preserve_source", "product_sfx", "ai_generated") else "auto"
    )
    clean_audio_dedupe = 1 if audio_dedupe else 0
    clean_auto_dubbing = 1 if auto_dubbing else 0
    clean_dub_bg = auto_dub_bg_mode if auto_dub_bg_mode in ("keep_all", "strip_vocals", "mute_bg") else "keep_all"
    clean_dub_style = (
        auto_dub_style if auto_dub_style in ("solo_hook", "duo_dialogue", "problem_solution") else "solo_hook"
    )
    clean_dub_auto_script = 1 if auto_dub_auto_script else 0
    now = utc_now_iso()

    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO remake_jobs (
                job_id, title, submitter, mode, note, status, progress_text,
                reference_video_rel, product_image_rel, owner_user_id,
                audio_mode, audio_dedupe, product_sfx_rel, product_size_spec, product_action,
                auto_dubbing, auto_dub_bg_mode, auto_dub_style, auto_dub_auto_script,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                clean_title,
                clean_submitter,
                clean_mode,
                (note or "").strip(),
                "queued_preprocess",
                "已提交，等待本机切镜抽帧...",
                f"input/{ref_dest.name}",
                product_image_rel,
                (owner_user_id or "").strip(),
                clean_audio_mode,
                clean_audio_dedupe,
                product_sfx_rel,
                clean_size_spec,
                clean_product_action,
                clean_auto_dubbing,
                clean_dub_bg,
                clean_dub_style,
                clean_dub_auto_script,
                now,
                now,
            ),
        )
        conn.commit()
    _bump_jobs_mutation_seq()
    return get_remake_job(job_id)


def get_remake_job_media_meta(job_id: str) -> dict[str, str]:
    """极速获取任务归属人与 3 条视频相对路径（供媒体 Range 分片流与海报接口 0.01ms 鉴权使用）。"""
    init_remake_db()
    db_k = str(_db_path())
    cache_key = (db_k, job_id)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        hit = _JOB_ACCESS_CACHE.get(cache_key)
        if hit is not None and hit[0] > now_mono:
            return hit[1]
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT job_id, owner_user_id, output_subtitled_rel, output_clean_rel, reference_video_rel, updated_at
            FROM remake_jobs WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到复刻任务: {job_id}")
    meta = {
        "job_id": str(row["job_id"]),
        "owner_user_id": str(row["owner_user_id"] or ""),
        "output_subtitled_rel": str(row["output_subtitled_rel"] or ""),
        "output_clean_rel": str(row["output_clean_rel"] or ""),
        "reference_video_rel": str(row["reference_video_rel"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }
    with _CACHE_LOCK:
        _JOB_ACCESS_CACHE[cache_key] = (now_mono + 15.0, meta)
    return meta


def compute_remake_jobs_etag(
    *,
    status: str | None = None,
    submitter: str | None = None,
    owner_user_id: str | None = None,
    limit: int = 100,
    gpu_count: int = 1,
) -> str:
    """0.3ms 索引聚合计算任务列表指纹 ETag，免去轮询无变更时 500+ 行 JSON 序列化与 plan.json stat 开销。"""
    init_remake_db()
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if submitter:
        clauses.append("submitter = ?")
        params.append(submitter)
    if owner_user_id is not None:
        clauses.append("owner_user_id = ?")
        params.append(owner_user_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _connect() as conn:
        agg = conn.execute(
            f"SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(SUM(shots_done), 0) FROM remake_jobs {where}",
            params,
        ).fetchone()
        active_rows = conn.execute(
            """
            SELECT job_id, status, updated_at, shots_done, progress_text, error_text, linked_dub_id, shot_states_json
            FROM remake_jobs
            WHERE status != 'done'
            ORDER BY job_id ASC
            """
        ).fetchall()
    h = hashlib.blake2b(digest_size=12)
    head = f"{_db_path()}|{_JOBS_MUTATION_SEQ}|{status or ''}|{submitter or ''}|{owner_user_id or '*'}|{limit}|{gpu_count}|{tuple(agg) if agg else ()}"
    h.update(head.encode("utf-8"))
    for r in active_rows:
        h.update(
            f"|{r['job_id']}:{r['status']}:{r['updated_at']}:{r['shots_done']}:{r['progress_text']}:{r['error_text']}:{r['linked_dub_id']}:{r['shot_states_json']}".encode(
                "utf-8"
            )
        )
    return f'W/"jobs-{h.hexdigest()}"'


def get_remake_job(job_id: str) -> dict[str, Any]:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM remake_jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到复刻任务: {job_id}")
    return _row_to_dict(row)


def list_remake_jobs(
    status: str | None = None,
    submitter: str | None = None,
    owner_user_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    init_remake_db()
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if submitter:
        clauses.append("submitter = ?")
        params.append(submitter)
    if owner_user_id is not None:
        clauses.append("owner_user_id = ?")
        params.append(owner_user_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM remake_jobs {where} ORDER BY created_at DESC, rowid DESC LIMIT ?"
    params.append(max(1, min(2000, int(limit))))
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_dict(r) for r in rows]


def update_remake_job(job_id: str, **fields: Any) -> dict[str, Any]:
    init_remake_db()
    allowed = {
        "title",
        "submitter",
        "mode",
        "note",
        "status",
        "progress_text",
        "error_text",
        "contact_sheet_rel",
        "analysis_brief_rel",
        "shots_total",
        "shots_done",
        "output_clean_rel",
        "output_subtitled_rel",
        "agent_session_id",
        "shot_states_json",
        "audio_mode",
        "audio_dedupe",
        "reference_audio_rel",
        "product_sfx_rel",
        "product_action",
        "auto_dubbing",
        "auto_dub_bg_mode",
        "auto_dub_style",
        "auto_dub_auto_script",
        "linked_dub_id",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if "audio_dedupe" in updates:
        updates["audio_dedupe"] = 1 if updates["audio_dedupe"] else 0
    if "auto_dubbing" in updates:
        updates["auto_dubbing"] = 1 if updates["auto_dubbing"] else 0
    if "auto_dub_auto_script" in updates:
        updates["auto_dub_auto_script"] = 1 if updates["auto_dub_auto_script"] else 0
    updates["updated_at"] = utc_now_iso()
    sets = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [job_id]
    with _connect() as conn:
        cur = conn.execute(f"UPDATE remake_jobs SET {sets} WHERE job_id = ?", values)
        conn.commit()
        if cur.rowcount == 0:
            raise FileNotFoundError(f"找不到复刻任务: {job_id}")
    _bump_jobs_mutation_seq(clear_job_id=job_id)
    return get_remake_job(job_id)


def claim_next_job(from_status: RemakeJobStatus, to_status: RemakeJobStatus, progress_text: str) -> dict[str, Any] | None:
    """原子认领最早一条处于 from_status 的任务。"""
    init_remake_db()
    now = utc_now_iso()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT job_id FROM remake_jobs WHERE status = ? ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (from_status,),
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        jid = row["job_id"]
        conn.execute(
            "UPDATE remake_jobs SET status = ?, progress_text = ?, error_text = '', updated_at = ? WHERE job_id = ?",
            (to_status, progress_text, now, jid),
        )
        conn.commit()
    _bump_jobs_mutation_seq(clear_job_id=jid)
    return get_remake_job(jid)


def has_job_in_status(status: RemakeJobStatus) -> bool:
    """检查是否存在任意处于指定状态的任务。"""
    init_remake_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM remake_jobs WHERE status = ? LIMIT 1",
            (status,),
        ).fetchone()
    return row is not None


def count_jobs_in_status(status: RemakeJobStatus) -> int:
    """统计处于指定状态的任务数量。"""
    init_remake_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM remake_jobs WHERE status = ?",
            (status,),
        ).fetchone()
    return int(row["cnt"]) if row is not None else 0


def fail_stale_analyzing_jobs(timeout_sec: int) -> int:
    """将长时间未提交 plan.json 的 analyzing 任务标为失败，避免阻塞后续排队。"""
    if timeout_sec <= 0:
        return 0
    init_remake_db()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    expired_ids: list[str] = []
    with _connect() as conn:
        rows = conn.execute(
            "SELECT job_id, updated_at FROM remake_jobs WHERE status = 'analyzing'"
        ).fetchall()
        for r in rows:
            try:
                upd = datetime.fromisoformat(str(r["updated_at"]))
                if upd.tzinfo is None:
                    upd = upd.replace(tzinfo=timezone.utc)
                if (now_dt - upd).total_seconds() >= timeout_sec:
                    expired_ids.append(str(r["job_id"]))
            except ValueError:
                continue
        for jid in expired_ids:
            conn.execute(
                """
                UPDATE remake_jobs
                SET status = 'failed',
                    progress_text = '智能体分析超时（可点重试重新触发）',
                    error_text = ?,
                    updated_at = ?
                WHERE job_id = ? AND status = 'analyzing'
                """,
                (
                    f"Orca 智能体超过 {timeout_sec}s 未提交 plan.json，已自动释放队列，可点击重试重新唤起。",
                    now_iso,
                    jid,
                ),
            )
        conn.commit()
    if expired_ids:
        _bump_jobs_mutation_seq()
    return len(expired_ids)


def list_finished_jobs_with_open_terminals(limit: int = 50) -> list[dict[str, Any]]:
    """列出已结束分析（非 analyzing）但仍挂载未关闭 Orca 受管 Worker（ctx_*）或终端句柄（term_*）的任务。"""
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM remake_jobs
            WHERE status != 'analyzing'
              AND (agent_session_id LIKE 'ctx_%' OR agent_session_id LIKE 'term_%')
            ORDER BY updated_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def mark_remake_job_failed(job_id: str, reason: str) -> dict[str, Any]:
    """显式将任务标为失败（供后台智能体上报无法自动修复的素材异常）。"""
    clean_reason = (reason or "").strip() or "智能体分析失败"
    return update_remake_job(
        job_id,
        status="failed",
        progress_text="智能体分析失败（可查看原因后重试）",
        error_text=clean_reason,
    )


def recover_interrupted_jobs() -> int:
    """服务重启时自动恢复中断任务，支持断点续跑。"""
    init_remake_db()
    now = utc_now_iso()
    recovered = 0
    with _connect() as conn:
        c1 = conn.execute(
            "UPDATE remake_jobs SET status = 'queued_preprocess', progress_text = '服务重启，重新排队切镜...', updated_at = ? WHERE status = 'preprocessing'",
            (now,),
        )
        c2 = conn.execute(
            "UPDATE remake_jobs SET status = 'queued_render', progress_text = '服务重启，自动断点续跑...', updated_at = ? WHERE status IN ('generating', 'compositing')",
            (now,),
        )
        conn.commit()
        recovered = c1.rowcount + c2.rowcount
    if recovered:
        _bump_jobs_mutation_seq()
    return recovered


_PRODUCT_SILHOUETTE_RE = re.compile(
    r"\b(?:"
    r"(?:purely|strictly|merely|simply|only)\s+as\s+a\b(?:[^\n.]|\d\.\d){0,95}\bsilhouette"
    r"|as\s+a\s+(?:compact|tiny|small|simple|smooth|plain|solid|matte|round)\b(?:[^\n.]|\d\.\d){0,85}\b(?:sphere|spherical|ball|round|toy|product)\s+silhouette"
    r"|(?:featureless|untextured|smooth\s+plain|plain\s+smooth)\s+(?:[a-z0-9-]+\s+){0,4}(?:sphere|ball|toy|product|disc|saucer)"
    r")\b",
    re.IGNORECASE,
)

_PRODUCT_MOLD_STRUCTURE_WORDS = frozenset(
    {
        "groove",
        "grooves",
        "grooved",
        "molded",
        "hexagonal",
        "triangular",
        "ribbed",
        "ridge",
        "ridges",
        "dimple",
        "dimples",
        "dimpled",
        "textured",
        "petal",
        "petals",
        "led",
        "leds",
        "embossed",
        "carved",
    }
)

_SUBJECT1_PICTURE1_LINE_RE = re.compile(
    r"^\s*[-*]?\s*(?:subject_definitions\s*:\s*)?<Subject\s+1>[^\n]*<Picture\s+1>[^\n]*",
    re.IGNORECASE | re.MULTILINE,
)

_NOTE_EXPLICIT_SWAP_PRODUCT_RE = re.compile(
    r"(?:"
    r"(?:产品|玩具|商品)\s*(?:换成|改为|替换成|替换为|改成)"
    r"|(?:按|照|根据|参考)\s*(?:上传的?|所选的?|这张)\s*(?:产品图|商品图|主图|白底图)"
    r"|(?<!不)(?<!不用)(?<!不要)(?<!勿)(?<!别)(?<!无需)(?:只\s*|仅\s*)?(?<!不)(?<!不用)(?<!不要)(?<!勿)(?<!别)(?<!无需)(?:换|替换|更换)\s*(?:产品|玩具|商品)"
    r"|(?:换成|替换成|改为|改成)\s*(?:上传的?|所选的?|我们的?|新)\s*(?:产品|玩具|商品)"
    r")",
    re.IGNORECASE,
)

_NOTE_KEEP_REF_PRODUCT_PATTERNS = (
    re.compile(
        r"沿用\s*(?:参考|原片|原视频)(?!(?:视频|片中|里|中|的)*\s*(?:动作|运镜|节奏|镜头|切镜|音乐|音效|原声|声音|配音|音轨|字幕|文案|构图|卡点|背景|场景|环境|宠物|狗狗|猫咪|人物|模特))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:保留|保持|使用|用回)\s*(?:参考|原片|原视频)(?:视频|片中|里|中|的)*\s*(?:[^，,。；;\n]{0,10})?(?:产品|玩具|商品|机器人|变形\S{0,8}|飞碟\S{0,4}|球|主体|同款|原物)(?!\s*(?:的)?\s*(?:[a-zA-Z0-9\u4e00-\u9fff]{0,4})?(?:原声|音效|声音|配音|音轨|音乐|节奏|动作|运镜|轨迹|物理))",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:不换|不更换|不替换|无需更换|不用换)\s*(?:产品|玩具|商品)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:勿改|不改|不要改|别改|不用改)\s*(?:(?:原片|原视频|参考|片中|画面里)(?:的)?\s*(?:[^，,。；;\n]{0,8})?(?:产品|玩具|商品|球)|(?:玩具|各色球|三个球)(?:的)?(?:各自)?(?:颜色|外观|原色)?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:只|仅)?\s*(?:换|改)[^。；;\n]{0,10}(?:鞋子|鞋|运动鞋|拖鞋|靴子|衣服|上衣|裤子|穿搭|袖子)[，,、\s]+(?:勿改|不改|不要改|别改|不用改)\s*(?:产品|玩具|商品|球)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:原片|原视频|参考|片中|画面里)(?:的)?\s*(?:[^，,。；;\n]{0,8})?(?:产品|玩具|商品|球)(?!图)(?:本体|本身|外观|颜色|各自颜色|款式)?\s*(?:全部|全都|都|均|一律)?\s*(?:保持不变|不变|不改|不动|保留原色|保留原样)",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:[，,。；;\s]*)(?:除了)?\s*(?:只|仅|只要|只需)?\s*(?:换|改|替换|更换)(?:一个|一下|一双|一件|一条|一套|个|双|件|条)?\s*"
        r"(?:(?!(?:产品|玩具|商品|球|飞碟|机器人))[a-zA-Z0-9\u4e00-\u9fff]{0,6})?"
        r"(?:鞋子|鞋|运动鞋|球鞋|拖鞋|靴子|衣服|上衣|裤子|穿搭|服装|袖子|袜子|手套|美甲|指甲|钩子|字幕|文案|贴字)"
        r"\s*[，,。；;\s]+"
        r"(?:其他|其余|别的|剩下的?)(?:东西|地方|部分|内容|元素|画面|物体|玩具|产品)?\s*(?:全部|全都|都|均|一律)?\s*(?:保持不变|不变|不动|不要变|不要动|别动|不用变|不用改|原样|照旧|保留)(?:[，,。；;！!\s]*)$",
        re.IGNORECASE,
    ),
)

_NON_PRODUCT_ONLY_SWAP_PROMPT_RE = re.compile(
    r"\b(?:swap|replace|change|modify)\s+only\s+(?:the\s+)?(?:person'?s\s+|model'?s\s+|wearer'?s\s+|human'?s\s+|user'?s\s+)?(?:original\s+)?"
    r"(?:footwear|shoes?|sneakers?|boots?|slippers?|sandals?|socks?|clothing|clothes|outfit|shirt|top|pants|jeans|trousers|sleeves?|gloves?|nails?|manicure)\b",
    re.IGNORECASE,
)

_UNFOLDED_SAUCER_MOLD_WORDS = frozenset({"saucer", "saucers", "disc", "petal", "petals"})

_COLOR_FAMILY_MAP: dict[str, str] = {
    "pink": "pink",
    "magenta": "pink",
    "rose": "pink",
    "fuchsia": "pink",
    "red": "red",
    "crimson": "red",
    "scarlet": "red",
    "green": "green",
    "lime": "green",
    "blue": "blue",
    "navy": "blue",
    "cyan": "blue",
    "teal": "blue",
    "yellow": "yellow",
    "gold": "yellow",
    "orange": "orange",
    "purple": "purple",
    "violet": "purple",
}

_SUBJECT1_FOLDED_BALL_STATE_RE = re.compile(
    r"<Subject\s+1>[^.\n]{0,90}\b(?:"
    r"(?:in\s+(?:its\s+)?)?(?:compact\s+|closed\s+|folded\s+|unopened\s+){1,3}(?:round\s+|spherical\s+)?(?:ball|sphere)\s*(?:state|form|mode)?"
    r"|(?:folded|closed)\s+into\s+a\s+(?:[a-z0-9-]+\s+){0,3}(?:ball|sphere)"
    r")",
    re.IGNORECASE,
)

_SUBJECT1_UNFOLDED_SAUCER_STATE_RE = re.compile(
    r"<Subject\s+1>[^.\n]{0,90}\b(?:"
    r"(?:flattened|pressed|popped|opened)\s+(?:flat\s+|open\s+)*(?:into|as)\b[^.\n]{0,50}\b(?:saucer|disc)"
    r"|(?:lies?|rests?|sits?|visible)\s+(?:flattened|flat|open)\b[^.\n]{0,50}\b(?:saucer|disc)"
    r"|as\s+a\s+(?:flat|flattened|open|six-petal|flower-shaped)\b[^.\n]{0,40}\b(?:saucer|disc)"
    r")",
    re.IGNORECASE,
)

_COLORED_UNFOLDED_SAUCER_RE = re.compile(
    r"\b(?<!original\s)(?P<color>hot-pink|pink|magenta|rose|fuchsia|red|crimson|scarlet|neon\s+green|lime\s+green|green|lime|royal\s+blue|sky\s+blue|blue|cyan|yellow|orange|purple|violet)"
    r"\s+(?:flat|flattened|open|unfolded|pressed-open|expanded|six-petal|flower-shaped)"
    r"(?:\s+[a-z0-9-]+){0,4}\s+(?:saucer|disc)(?:\s+toy)?\b",
    re.IGNORECASE,
)

_UNFOLDED_ROBOT_ANATOMY_WORDS = frozenset(
    {
        "helmet",
        "visor",
        "torso",
        "chest",
        "waist",
        "forearm",
        "forearms",
        "fists",
        "thigh",
        "thighs",
        "shin",
        "shins",
        "knee",
        "knees",
        "feet",
        "bipedal",
        "humanoid",
    }
)

_CLOSED_SHELL_STAGE_RE = re.compile(
    r"\b(?:"
    r"(?:mostly|nearly|fully|completely|entirely|still|intact|unopened)\s+closed\s+(?:[a-z0-9-]+\s+){0,4}(?:basketball|soccer|football|ball|sphere|spherical|egg|capsule|cube|shell|form|mode)"
    r"|closed\s+(?:[a-z0-9-]+\s+){0,3}(?:basketball|soccer|football|ball|sphere|spherical|egg|capsule|shell)\s+(?:form|mode|state|stage|halves|seams?)"
    r"|hold(?:s|ing)?\s+the\s+(?:(?:nearly|mostly|fully)\s+)?closed\s+(?:[a-z0-9-]+\s+){0,3}(?:basketball|soccer|football|ball|sphere|egg|capsule|shell)"
    r")\b",
    re.IGNORECASE,
)

_UNFOLDED_ACTION_STAGE_RE = re.compile(
    r"\b(?:fully\s+transformed|upright\s+robot|standing\s+(?:robot|stance)|superhero\s+stance)\b",
    re.IGNORECASE,
)


_NOTE_CAMERA_ANGLE_RISK_RE = re.compile(
    r"(?:拍摄角度|换机位|改机位|调整机位|切换视角|换视角|改视角|镜头拉近|镜头拉远|改为俯拍|改成俯拍|改为仰拍|改成仰拍|落地窗前)",
    re.IGNORECASE,
)
_NOTE_GIANT_BREED_RISK_RE = re.compile(
    r"(?:藏獒|藏婪|伯恩山|阿拉斯加|苏俄牧羊犬|大丹犬|高加索犬|圣伯纳|马犬)",
    re.IGNORECASE,
)
_SINGLE_INSTANCE_GUARD_RE = re.compile(
    r"(?:only\s+one\s+single|strictly\s+one\s+single|(?:no|zero)\s+duplicate\s+(?:foreground\s+)?(?:toy|product|object|cop(?:y|ies)))",
    re.IGNORECASE,
)
_SINGLE_INSTANCE_GUARD_CLAUSE = (
    "Maintain strictly one single product instance matching the source video with zero duplicate foreground copies."
)


def note_keeps_reference_product(note: str) -> bool:
    """判定提单备注是否明确要求沿用参考原片中的产品本体（仅换背景/人物/钩子，不换产品外观颜色）。"""
    text = (note or "").strip()
    if not text:
        return False
    if _NOTE_EXPLICIT_SWAP_PRODUCT_RE.search(text):
        return False
    return any(pat.search(text) for pat in _NOTE_KEEP_REF_PRODUCT_PATTERNS)


def job_keeps_reference_product(job: dict[str, Any]) -> bool:
    """统一判定任务是否走「沿用原片产品（原生 v2v）」模式：显式 product_action 开关优先，历史备注正则兜底。"""
    if str(job.get("product_action") or "").strip() == "keep_ref_product":
        return True
    return note_keeps_reference_product(str(job.get("note") or ""))


def detect_job_input_risk_warnings(
    *,
    note: str = "",
    product_action: str = "swap_product",
    size_spec: str = "",
    product_image_path: Path | None = None,
) -> list[str]:
    """统一检测提单上游风险（供质检取证包与预检复用，不阻断正常业务）。"""
    warnings: list[str] = []
    clean_note = (note or "").strip()
    clean_size = (size_spec or "").strip()
    pa = (product_action or "swap_product").strip()

    if pa != "keep_ref_product" and not clean_size:
        warnings.append("产品真实尺寸锚点留空（小件自动留白归一化未生效，易增大产品比例漂移风险）")
    if clean_note and _NOTE_CAMERA_ANGLE_RISK_RE.search(clean_note):
        warnings.append("提单备注包含改拍摄角度/机位/落地窗前要求（rv2v 严格锁死原片像素运镜，强改机位易引发画面畸变或重影）")
    if clean_note and _NOTE_GIANT_BREED_RISK_RE.search(clean_note):
        warnings.append("提单备注包含大型/巨型犬种替换要求（若原片为中小型宠物，跨体型换宠容易拉偏产品视觉比例）")
    if pa == "swap_product" and clean_note and note_keeps_reference_product(clean_note):
        warnings.append("提单方式选了「替换为所选产品」但备注要求保留原片产品（已自动兜底识别为沿用原片产品）")

    if product_image_path is not None and product_image_path.is_file():
        try:
            from PIL import Image

            with Image.open(product_image_path) as im:
                w, h = im.size
                if w > 0 and h > 0:
                    ratio = max(w / float(h), h / float(w))
                    if ratio >= 1.85:
                        warnings.append(
                            f"上传的产品图宽高比偏极端（{w}x{h}），疑似长条海报图或多图拼接图，建议改用 1:1 纯白底单品图"
                        )
        except Exception:
            pass
    return warnings


def _inject_single_instance_guard(prompt: str) -> str:
    """为结构化 Ref2VA 镜头温和补齐单实例防重影句（幂等，避免 H3 前景凭空多贴重复产品，同时不污染极简占位词）。"""
    if not prompt or _SINGLE_INSTANCE_GUARD_RE.search(prompt):
        return prompt
    if not re.search(r"\b(?:subject_definitions|detailed_description|summary)\s*:", prompt, re.IGNORECASE):
        return prompt
    marker = re.search(r"(?:^|\n)\s*(?:overall_soundscape|non_diegetic_music)\s*:", prompt, re.IGNORECASE)
    if marker:
        pos = marker.start()
        head = prompt[:pos].rstrip()
        tail = prompt[pos:].lstrip("\n")
        return f"{head}\n{_SINGLE_INSTANCE_GUARD_CLAUSE}\n{tail}"
    return f"{prompt.rstrip()}\n{_SINGLE_INSTANCE_GUARD_CLAUSE}"


def _apply_plan_product_anchor_and_guards(
    plan: RemakePlan,
    enabled_shots: list[RemakeShotPlan],
    *,
    planned_t2i_rel: str = "",
    keep_ref_product: bool = False,
) -> None:
    """代码级跨镜一致性装配：
    1) 当 plan.product_anchor 填写了完整英文产品定义时，自动确保所有挂靠静态产品图的镜头同步具备该 <Subject 1> 锚点；
    2) 为所有挂靠单品产品图的镜头自动补齐单实例防重影约束，抑制模型在前景凭空多贴超大重复产品。
    """
    anchor = (plan.product_anchor or "").strip()
    if anchor:
        # 去掉可能自带的 <Subject 1> 前缀，统一组装标准行
        anchor_body = re.sub(
            r"^\s*[-*]?\s*<Subject\s+1>\s*(?:\(\s*from\s+<Picture\s+1>\s*\)|from\s+<Picture\s+1>)?\s*[:：\-]?\s*",
            "",
            anchor,
            flags=re.IGNORECASE,
        ).strip()
        anchor_line = f"<Subject 1> (from <Picture 1>): {anchor_body}" if anchor_body else ""
    else:
        anchor_line = ""

    for shot in enabled_shots:
        if not shot.reference_images:
            continue
        norm_refs = [str(r or "").replace("\\", "/").lstrip("./") for r in shot.reference_images]
        non_char_refs = [r for r in norm_refs if not (planned_t2i_rel and r == planned_t2i_rel)]
        if not non_char_refs:
            continue

        if anchor_line:
            subj_match = _SUBJECT1_PICTURE1_LINE_RE.search(shot.prompt)
            if subj_match is None:
                # 镜头漏写 <Subject 1> 定义行时，自动插入到 subject_definitions 段内
                sd_match = re.search(r"(^\s*subject_definitions\s*:)", shot.prompt, re.IGNORECASE | re.MULTILINE)
                if sd_match:
                    insert_pos = sd_match.end()
                    shot.prompt = f"{shot.prompt[:insert_pos]}\n{anchor_line}{shot.prompt[insert_pos:]}"
                else:
                    shot.prompt = f"subject_definitions:\n{anchor_line}\n{shot.prompt}"
            else:
                cur_line = subj_match.group(0)
                cur_words = set(re.findall(r"[a-z0-9]+", cur_line.lower()))
                anchor_mold = set(re.findall(r"[a-z0-9]+", anchor_line.lower())) & _PRODUCT_MOLD_STRUCTURE_WORDS
                # 若本镜 <Subject 1> 删减了模具特征词，直接用顶层 product_anchor 自动补齐
                if anchor_mold and not (cur_words & _PRODUCT_MOLD_STRUCTURE_WORDS):
                    shot.prompt = (
                        shot.prompt[: subj_match.start()]
                        + anchor_line
                        + shot.prompt[subj_match.end() :]
                    )

        if not keep_ref_product:
            shot.prompt = _inject_single_instance_guard(shot.prompt)


def _validate_product_appearance_consistency(
    enabled_shots: list[RemakeShotPlan],
    planned_t2i_rel: str = "",
    *,
    keep_ref_product: bool = False,
) -> None:
    """拦截将产品降级写成纯轮廓剪影、跨镜阉割模具特征、以及沿用原片产品/变形闭合镜强塞展开态单图的写词失误。"""
    subj1_by_product_ref: dict[str, list[tuple[str, int, set[str]]]] = {}

    for shot in enabled_shots:
        if not shot.reference_images:
            continue
        norm_refs = [str(r or "").replace("\\", "/").lstrip("./") for r in shot.reference_images]
        non_char_refs = [r for r in norm_refs if not (planned_t2i_rel and r == planned_t2i_rel)]
        if keep_ref_product and non_char_refs:
            raise ValueError(
                f"当前任务备注明确要求沿用原片产品/不换产品，镜头 {shot.shot_id} 不得将静态产品参考图（{non_char_refs[0]}）挂入 reference_images，"
                "否则 H3 rv2v 会用单张静态姿态覆盖原片连续变形或互动过程；无新增替换角色的镜头请设 reference_images=[] 走原生 v2v"
                "（有替换角色镜仅保留 assets/character_clean.png），并在提示词中移除 <Picture 1> 产品图引用、改为锁定保留原片前景物体的当前形态阶段与动作。"
            )

        first_ref = norm_refs[0]
        # 纯角色/宠物反应镜（产品已出画，仅挂了角色定妆照作为 <Picture 1>）跳过产品外观剪影检查
        if not non_char_refs:
            continue
        prod_ref = non_char_refs[0]

        non_prod_swap_match = _NON_PRODUCT_ONLY_SWAP_PROMPT_RE.search(shot.prompt)
        if non_prod_swap_match:
            bad_clause = non_prod_swap_match.group(0).strip()
            raise ValueError(
                f"镜头 {shot.shot_id} 的提示词声明仅替换鞋子/服饰配件（“{bad_clause}”）而不更换原片产品，但 reference_images 仍挂载了静态产品图（{prod_ref}），"
                "会导致 H3 rv2v 将单张参考图的颜色或展开形态强行套染到原片同款异色或不同姿态产品上造成串色；"
                "请将该镜静态产品图从 reference_images 移除（无角色定妆图时设 [] 走原生 v2v）并移除 <Picture 1> 产品图引用。"
            )

        sil_match = _PRODUCT_SILHOUETTE_RE.search(shot.prompt)
        if sil_match:
            bad_phrase = sil_match.group(0).strip()
            raise ValueError(
                f"镜头 {shot.shot_id} 的提示词将产品写成纯轮廓/无纹理剪影（“{bad_phrase}”），"
                "会诱导模型抹掉产品模具凹槽、纹理或灯环细节；请改为自然远距模具质感描述，严禁使用 sphere silhouette / purely as a ... silhouette / featureless。"
            )

        subj_match = _SUBJECT1_PICTURE1_LINE_RE.search(shot.prompt)
        if subj_match:
            line = subj_match.group(0)
            words = re.findall(r"[a-z0-9]+", line.lower())
            summary_split = re.split(r"^\s*summary\s*:", shot.prompt, maxsplit=1, flags=re.IGNORECASE | re.MULTILINE)
            action_body = summary_split[1] if len(summary_split) > 1 else ""
            robot_parts = set(words) & _UNFOLDED_ROBOT_ANATOMY_WORDS
            if len(robot_parts) >= 3:
                closed_match = _CLOSED_SHELL_STAGE_RE.search(action_body) if action_body else None
                if closed_match and not _UNFOLDED_ACTION_STAGE_RE.search(action_body):
                    closed_phrase = closed_match.group(0).strip()
                    parts_preview = ", ".join(sorted(robot_parts)[:5])
                    raise ValueError(
                        f"镜头 {shot.shot_id} 处于闭合球体/外壳初始过渡阶段（“{closed_phrase}”），但同时挂靠了展开态产品参考图并在 <Subject 1> 中堆砌了展开态机器人肢体结构（{parts_preview}），"
                        "会导致 H3 从开头就直接坍缩渲染出完整站立机器人；请将该闭合过渡镜的展开态产品图从 reference_images 移除（无角色镜设 [] 走 v2v），"
                        "且提示词仅描述当前镜头真实可见的闭合外壳颜色、纹理与分缝动作（严禁提前描写尚未露出的头部与四肢）。"
                    )
            if (set(words) & _UNFOLDED_SAUCER_MOLD_WORDS) and action_body:
                detailed_split = re.split(
                    r"^\s*detailed_description\s*:",
                    shot.prompt,
                    maxsplit=1,
                    flags=re.IGNORECASE | re.MULTILINE,
                )
                scene_body = detailed_split[1] if len(detailed_split) > 1 else action_body
                if _SUBJECT1_FOLDED_BALL_STATE_RE.search(scene_body) and not _SUBJECT1_UNFOLDED_SAUCER_STATE_RE.search(scene_body):
                    subj_head = re.split(
                        r"\b(?:featuring|with\s+a|accented\s+with)\b",
                        line,
                        maxsplit=1,
                        flags=re.IGNORECASE,
                    )[0]
                    subj_head_tokens = re.findall(r"[a-z]+", subj_head.lower())
                    subj_color_families = {_COLOR_FAMILY_MAP[t] for t in subj_head_tokens if t in _COLOR_FAMILY_MAP}
                    for cm in _COLORED_UNFOLDED_SAUCER_RE.finditer(scene_body):
                        other_tokens = re.findall(r"[a-z]+", cm.group("color").lower())
                        other_families = {_COLOR_FAMILY_MAP[t] for t in other_tokens if t in _COLOR_FAMILY_MAP}
                        if other_families and (not subj_color_families or not (other_families <= subj_color_families)):
                            other_phrase = cm.group(0).strip()
                            raise ValueError(
                                f"镜头 {shot.shot_id} 同框存在另一颜色的展开态飞碟/产品（“{other_phrase}”），而目标颜色 <Subject 1> 在本镜处于折叠圆球态；"
                                f"此时挂载单色展开态参考图（{prod_ref}）会导致 H3 rv2v 按 2D 展开花瓣形状匹配并把参考图颜色错染到“{other_phrase}”上造成产品自己换色。"
                                "请移除本镜静态产品参考图（无角色定妆图时设 reference_images=[] 走原生 v2v），并在提示词中锁定原片各色玩具各自颜色与折叠/展开形态不变。"
                            )
            mold_feats = set(words) & _PRODUCT_MOLD_STRUCTURE_WORDS
            subj1_by_product_ref.setdefault(prod_ref, []).append((shot.shot_id, len(words), mold_feats))

    for rows in subj1_by_product_ref.values():
        rich_rows = [r for r in rows if len(r[2]) >= 2 and r[1] >= 18]
        if not rich_rows:
            continue
        anchor_sid, anchor_wlen, anchor_feats = max(rich_rows, key=lambda r: (len(r[2]), r[1]))
        for sid, wlen, feats in rows:
            if not feats and wlen <= int(anchor_wlen * 0.80):
                missing_str = ", ".join(sorted(anchor_feats))
                raise ValueError(
                    f"镜头 {sid} 的 <Subject 1> 定义删减了产品模具/结构特征（相对基准镜头 {anchor_sid} 丢失了 {missing_str}），"
                    "会导致中远景产品退化为光面纯色物体；请在所有含产品的镜头中复用完整的 <Subject 1> 尺寸与模具特征定义。"
                )


def save_remake_plan(job_id: str, plan: RemakePlan, queue_render: bool = True) -> dict[str, Any]:
    """校验并保存 plan.json，默认立刻推进到副机渲染队列。"""
    job = get_remake_job(job_id)
    if plan.job_id != job_id:
        plan.job_id = job_id
    enabled_shots = [s for s in plan.shots if s.enabled]
    if not enabled_shots:
        raise ValueError("plan.json 中至少需要 1 个启用的镜头（enabled=true）。")

    root = ensure_remake_job_dirs(job_id)
    planned_t2i_rel = ""
    if plan.character_t2i is not None:
        planned_t2i_rel = (plan.character_t2i.output_path or "assets/character_clean.png").replace("\\", "/").lstrip("./")
    for shot in enabled_shots:
        src = (root / shot.source_video).resolve()
        if root.resolve() not in src.parents or not src.exists():
            raise FileNotFoundError(f"镜头 {shot.shot_id} 的源视频不存在: {shot.source_video}")
        if not shot.prompt.strip():
            raise ValueError(f"镜头 {shot.shot_id} 的提示词为空。")
        if "TODO:" in shot.prompt:
            raise ValueError(f"镜头 {shot.shot_id} 的提示词仍包含 TODO 占位符，请先补全完整提示词。")
        if not shot.reference_images:
            # 空镜/产品出画镜允许 reference_images=[]（渲染期自动路由至 H3 原生无图 v2v），但禁止提示词残留 <Picture N>
            if re.search(r"<Picture\s+\d+>", shot.prompt, re.IGNORECASE):
                raise ValueError(
                    f"镜头 {shot.shot_id} 的 reference_images 为空（空镜 v2v 模式），提示词中不得引用 <Picture N>。"
                )
        else:
            for rel in shot.reference_images:
                norm_rel = str(rel or "").replace("\\", "/").lstrip("./")
                ref_path = (root / norm_rel).resolve()
                if root.resolve() not in ref_path.parents:
                    raise ValueError(f"镜头 {shot.shot_id} 的参考图路径非法: {rel}")
                if not ref_path.exists() and (not planned_t2i_rel or norm_rel != planned_t2i_rel):
                    raise FileNotFoundError(f"镜头 {shot.shot_id} 的参考图不存在: {rel}")

    keep_ref_product = job_keeps_reference_product(job)
    _apply_plan_product_anchor_and_guards(
        plan,
        enabled_shots,
        planned_t2i_rel=planned_t2i_rel,
        keep_ref_product=keep_ref_product,
    )
    _validate_product_appearance_consistency(
        enabled_shots,
        planned_t2i_rel=planned_t2i_rel,
        keep_ref_product=keep_ref_product,
    )

    plan_path = root / "plan.json"
    tmp = plan_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(plan.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(plan_path)
    _bump_jobs_mutation_seq(clear_job_id=job_id)

    if queue_render:
        return update_remake_job(
            job_id,
            mode=plan.mode,
            status="queued_render",
            progress_text=f"本机分析写词完成（共 {len(enabled_shots)} 镜），排队等待副机生成...",
            error_text="",
            shots_total=len(enabled_shots),
            shots_done=0,
            shot_states_json="{}",
        )
    return job


def load_remake_plan(job_id: str) -> RemakePlan:
    root = remake_job_dir(job_id)
    plan_path = root / "plan.json"
    if not plan_path.exists():
        raise FileNotFoundError(f"任务 {job_id} 尚未生成 plan.json")
    raw = json.loads(plan_path.read_text(encoding="utf-8"))
    return RemakePlan.model_validate(raw)


def retry_remake_job(job_id: str) -> dict[str, Any]:
    """重试失败或待分析任务：有 plan.json 则断点续跑副机生成，已切镜则重走智能体分析，否则重跑切镜。"""
    job = get_remake_job(job_id)
    if job["status"] in ("preprocessing", "generating", "compositing"):
        raise ValueError("任务正在运行中，无需重试。")
    root = remake_job_dir(job_id)
    if (root / "plan.json").exists():
        return update_remake_job(
            job_id,
            status="queued_render",
            progress_text="已重新加入副机生成队列（已生成镜头将自动断点跳过）...",
            error_text="",
        )
    if (root / "analysis_brief.md").exists():
        return update_remake_job(
            job_id,
            status="waiting_analysis",
            progress_text="已重新排队等待 Orca 智能体分析写词...",
            error_text="",
            agent_session_id="",
        )
    return update_remake_job(
        job_id,
        status="queued_preprocess",
        progress_text="已重新加入切镜队列...",
        error_text="",
    )


def delete_remake_job(job_id: str) -> None:
    job = get_remake_job(job_id)
    if job["status"] in ("preprocessing", "generating", "compositing"):
        raise ValueError("任务正在执行中，暂不可删除。")
    with _connect() as conn:
        conn.execute("DELETE FROM remake_jobs WHERE job_id = ?", (job_id,))
        conn.commit()
    _bump_jobs_mutation_seq(clear_job_id=job_id)
    shutil.rmtree(remake_job_dir(job_id), ignore_errors=True)


def cleanup_old_remake_intermediates(
    retention_days: int = 7,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """无损归档清理历史已完成任务的中间渲染切片（source_shots / generated_shots / 单镜抽帧）：
    - 仅处理 status='done'、完成时间早于 retention_days 天，且无排查中/待系统修复反馈工单的任务；
    - 100% 永久保留 output/ 双母版成片、input/ 原片与产品图、assets/、plan.json 与 contact_sheet.jpg 质检拼图。
    """
    if int(retention_days) < 1:
        raise ValueError("保留天数 retention_days 至少为 1 天。")
    init_remake_db()
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=int(retention_days))
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT job_id, updated_at, created_at, output_clean_rel, output_subtitled_rel
            FROM remake_jobs j
            WHERE j.status = 'done'
              AND NOT EXISTS (
                  SELECT 1 FROM remake_feedbacks fb
                  WHERE fb.job_id = j.job_id
                    AND (fb.status IN ('queued_qa', 'investigating') OR (fb.needs_code_fix = 1 AND fb.is_fixed = 0))
              )
            """
        ).fetchall()

    jobs_matched = 0
    files_removed = 0
    bytes_freed = 0
    cleaned_job_ids: list[str] = []

    for r in rows:
        ts_raw = str(r["updated_at"] or r["created_at"] or "").strip()
        if not ts_raw:
            continue
        try:
            dt = datetime.fromisoformat(ts_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if dt >= cutoff_dt:
            continue

        jid = str(r["job_id"])
        root = remake_job_dir(jid)
        if not root.exists():
            continue
        # 安全保护：确认至少存在 1 条最终成片文件才清理中间过程片
        clean_rel = str(r["output_clean_rel"] or "").strip()
        sub_rel = str(r["output_subtitled_rel"] or "").strip()
        has_final = (bool(clean_rel) and (root / clean_rel).is_file()) or (bool(sub_rel) and (root / sub_rel).is_file())
        if not has_final:
            continue

        job_bytes = 0
        job_files = 0
        for sub_name in ("source_shots", "generated_shots"):
            sub_dir = root / sub_name
            if not sub_dir.is_dir():
                continue
            for fp in list(sub_dir.iterdir()):
                if fp.is_file():
                    job_bytes += fp.stat().st_size
                    job_files += 1
                    if not dry_run:
                        fp.unlink(missing_ok=True)
            if not dry_run:
                try:
                    sub_dir.rmdir()
                except OSError:
                    pass

        frames_dir = root / "frames"
        if frames_dir.is_dir():
            for fp in list(frames_dir.glob("S*.jpg")):
                if fp.is_file():
                    job_bytes += fp.stat().st_size
                    job_files += 1
                    if not dry_run:
                        fp.unlink(missing_ok=True)

        if job_files > 0:
            jobs_matched += 1
            files_removed += job_files
            bytes_freed += job_bytes
            cleaned_job_ids.append(jid)

    return {
        "retention_days": int(retention_days),
        "dry_run": bool(dry_run),
        "jobs_cleaned": jobs_matched,
        "files_removed": files_removed,
        "bytes_freed": bytes_freed,
        "mb_freed": round(bytes_freed / (1024 * 1024), 2),
        "sample_job_ids": cleaned_job_ids[:20],
    }


def backup_remake_db(
    *,
    keep_days: int = 7,
    backup_dir: Path | None = None,
    date_tag: str | None = None,
) -> dict[str, Any]:
    """使用 SQLite 原生在线热备份 API（`Connection.backup`）无锁生成每日快照，并自动轮转保留最近 N 份。"""
    init_remake_db()
    src_path = _db_path()
    target_dir = (backup_dir or (config.PROJECTS_DIR / "backups")).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    tag = (date_tag or datetime.now().strftime("%Y-%m-%d")).strip()
    final_path = target_dir / f"remake_{tag}.db"
    tmp_path = target_dir / f"remake_{tag}.db.tmp"
    tmp_path.unlink(missing_ok=True)

    src_conn = sqlite3.connect(str(src_path), timeout=15.0)
    dst_conn = sqlite3.connect(str(tmp_path), timeout=15.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    tmp_path.replace(final_path)

    max_keep = max(1, int(keep_days))
    snapshots = sorted(target_dir.glob("remake_*.db"), key=lambda p: p.name, reverse=True)
    pruned: list[str] = []
    for old_fp in snapshots[max_keep:]:
        try:
            old_fp.unlink()
            pruned.append(old_fp.name)
        except OSError:
            pass

    return {
        "backup_path": str(final_path),
        "size_bytes": final_path.stat().st_size if final_path.exists() else 0,
        "kept_count": min(len(snapshots), max_keep),
        "pruned": pruned,
    }


def _estimate_job_remaining_gpu_sec(job: dict[str, Any]) -> float:
    """估算单条进行中任务的剩余单卡 GPU 秒数（基于本机 RTX 5080 25 步 HD 实测约 4.9s/帧）。"""
    status = job.get("status", "")
    if status in ("done", "failed"):
        return 0.0
    if status == "compositing":
        return 25.0

    sec_per_frame = 4.9
    root = remake_job_dir(job["job_id"])
    plan_path = root / "plan.json"
    states = job.get("shot_states") if isinstance(job.get("shot_states"), dict) else {}

    if plan_path.exists():
        try:
            raw = json.loads(plan_path.read_text(encoding="utf-8"))
            shots = [s for s in raw.get("shots", []) if s.get("enabled", True)]
            rem = 25.0
            if raw.get("character_t2i"):
                char_rel = raw["character_t2i"].get("output_path", "assets/character_clean.png")
                if not (root / char_rel).exists():
                    rem += 18.0
            for s in shots:
                sid = str(s.get("shot_id", ""))
                frames = int(s.get("total_frames") or 56)
                st = (states.get(sid) or {}).get("status", "pending")
                if st == "done" or (root / "generated_shots" / f"{sid}.mp4").exists():
                    continue
                if st == "running":
                    rem += frames * sec_per_frame * 0.5
                else:
                    rem += frames * sec_per_frame
            return max(25.0, rem)
        except Exception:
            pass

    shots_total = int(job.get("shots_total") or 0)
    shots_done = int(job.get("shots_done") or 0)
    rem_shots = max(1, shots_total - shots_done) if shots_total > 0 else 6
    extra_analysis = 180.0 if status in ("queued_preprocess", "preprocessing", "waiting_analysis", "analyzing") else 0.0
    return rem_shots * 56.0 * sec_per_frame + extra_analysis + 25.0


def enrich_jobs_queue_eta(jobs: list[dict[str, Any]], gpu_count: int = 1) -> list[dict[str, Any]]:
    """为进行中任务补充全局排队位次与预计剩余分钟数（不泄露其他员工任务内容）。"""
    if not jobs:
        return jobs
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM remake_jobs
            WHERE status NOT IN ('done', 'failed')
            ORDER BY
                CASE status
                    WHEN 'compositing' THEN 0
                    WHEN 'generating' THEN 1
                    WHEN 'queued_render' THEN 2
                    WHEN 'analyzing' THEN 3
                    WHEN 'waiting_analysis' THEN 4
                    WHEN 'preprocessing' THEN 5
                    ELSE 6
                END ASC,
                created_at ASC,
                rowid ASC
            """
        ).fetchall()
    active_all = [_row_to_dict(r) for r in rows]
    total_active = len(active_all)
    gpus = max(1, int(gpu_count))

    meta_by_id: dict[str, dict[str, int]] = {}
    cum_gpu_sec = 0.0
    for idx, aj in enumerate(active_all):
        own_sec = _estimate_job_remaining_gpu_sec(aj)
        if aj["status"] in ("generating", "compositing"):
            ahead = 0
            eta_sec = own_sec / gpus
        else:
            ahead = idx
            eta_sec = (cum_gpu_sec + own_sec) / gpus
        cum_gpu_sec += own_sec
        meta_by_id[aj["job_id"]] = {
            "queue_jobs_ahead": ahead,
            "queue_total_active": total_active,
            "eta_minutes": max(1, int(round(eta_sec / 60.0))),
        }

    for j in jobs:
        info = meta_by_id.get(j["job_id"])
        if info:
            j.update(info)
        else:
            j["queue_jobs_ahead"] = 0
            j["queue_total_active"] = total_active
            j["eta_minutes"] = 0
    return jobs


# =====================================================================
# 成片问题反馈与专属质检诊断记录（remake_feedbacks）
# =====================================================================


def _feedback_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    raw_tags = d.pop("issue_tags_json", "[]") or "[]"
    try:
        parsed_tags = json.loads(raw_tags)
        d["issue_tags"] = [str(x) for x in parsed_tags] if isinstance(parsed_tags, list) else []
    except json.JSONDecodeError:
        d["issue_tags"] = []
    d["is_user_prompt_issue"] = bool(d.get("is_user_prompt_issue", 0))
    d["needs_code_fix"] = bool(d.get("needs_code_fix", 0))
    d["is_fixed"] = bool(d.get("is_fixed", 0))
    d["fix_summary"] = str(d.get("fix_summary") or "").strip()
    d["fix_commit"] = str(d.get("fix_commit") or "").strip()
    d["fixed_at"] = str(d.get("fixed_at") or "").strip()
    cat = str(d.get("root_cause_category") or "").strip()
    d["root_cause_category"] = cat
    d["root_cause_label"] = FEEDBACK_CATEGORY_LABELS.get(cat, "") if cat else ""
    return d


def create_remake_feedback(
    job_id: str,
    *,
    owner_user_id: str,
    submitter: str,
    issue_tags: list[str],
    user_description: str = "",
    affected_shots: str = "",
) -> dict[str, Any]:
    """创建一条成片问题反馈工单并推入专属质检队列。"""
    init_remake_db()
    job = get_remake_job(job_id)
    clean_tags = [str(t).strip()[:32] for t in (issue_tags or []) if str(t).strip()][:8]
    clean_desc = (user_description or "").strip()[:800]
    clean_shots = (affected_shots or "").strip()[:80]
    if not clean_tags and not clean_desc:
        raise ValueError("请至少勾选一个问题类型，或填写具体问题描述。")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    feedback_id = f"fb_{ts}_{uuid.uuid4().hex[:6]}"
    now = utc_now_iso()
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
    norm_tags_json = json.dumps(sorted(clean_tags), ensure_ascii=False)
    with _connect() as conn:
        active_row = conn.execute(
            """
            SELECT feedback_id, status FROM remake_feedbacks
            WHERE job_id = ? AND status IN ('queued_qa', 'investigating')
            ORDER BY created_at DESC LIMIT 1
            """,
            (job["job_id"],),
        ).fetchone()
        if active_row is not None:
            raise ValueError(
                f"该作品已有问题反馈（{active_row['feedback_id']}）正在质检排查中，请等待出报告后再查看，无需重复提交。"
            )
        recent_rows = conn.execute(
            """
            SELECT feedback_id, issue_tags_json, user_description FROM remake_feedbacks
            WHERE job_id = ? AND owner_user_id = ? AND created_at >= ?
            ORDER BY created_at DESC LIMIT 5
            """,
            (job["job_id"], (owner_user_id or "").strip(), recent_cutoff),
        ).fetchall()
        for rr in recent_rows:
            try:
                prev_tags = sorted(str(x) for x in json.loads(rr["issue_tags_json"] or "[]"))
            except json.JSONDecodeError:
                prev_tags = []
            prev_desc = str(rr["user_description"] or "").strip()
            if json.dumps(prev_tags, ensure_ascii=False) == norm_tags_json and prev_desc == clean_desc:
                raise ValueError(
                    f"30 分钟内已对该作品提交过相同反馈（{rr['feedback_id']}），请直接查看该条排查报告，勿重复提交。"
                )
        conn.execute(
            """
            INSERT INTO remake_feedbacks (
                feedback_id, job_id, job_title, owner_user_id, submitter,
                issue_tags_json, user_description, affected_shots,
                status, progress_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                feedback_id,
                job["job_id"],
                str(job.get("title") or job["job_id"])[:80],
                (owner_user_id or "").strip(),
                (submitter or "同事").strip()[:24],
                json.dumps(clean_tags, ensure_ascii=False),
                clean_desc,
                clean_shots,
                "queued_qa",
                "已提交，正在排队等待「成片质检员」排查...",
                now,
                now,
            ),
        )
        conn.commit()
    return get_remake_feedback(feedback_id)


def get_remake_feedback(feedback_id: str) -> dict[str, Any]:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM remake_feedbacks WHERE feedback_id = ?",
            (feedback_id,),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到问题反馈记录: {feedback_id}")
    return _feedback_row_to_dict(row)


def list_remake_feedbacks(
    *,
    owner_user_id: str | None = None,
    status: str | None = None,
    category: str | None = None,
    job_id: str | None = None,
    needs_code_fix: bool | None = None,
    is_fixed: bool | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    init_remake_db()
    clauses: list[str] = []
    params: list[Any] = []
    if owner_user_id is not None:
        clauses.append("owner_user_id = ?")
        params.append(owner_user_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if category:
        clauses.append("root_cause_category = ?")
        params.append(category)
    if job_id:
        clauses.append("job_id = ?")
        params.append(job_id)
    if needs_code_fix is not None:
        clauses.append("needs_code_fix = ?")
        params.append(1 if needs_code_fix else 0)
    if is_fixed is not None:
        clauses.append("is_fixed = ?")
        params.append(1 if is_fixed else 0)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(500, int(limit))))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM remake_feedbacks {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [_feedback_row_to_dict(r) for r in rows]


_ALLOWED_FEEDBACK_FIELDS = {
    "status",
    "progress_text",
    "error_text",
    "qa_session_id",
    "output_sheet_rel",
    "qa_brief_rel",
    "root_cause_category",
    "root_cause_confidence",
    "is_user_prompt_issue",
    "needs_code_fix",
    "diagnosis_summary",
    "evidence_detail",
    "actionable_advice",
    "is_fixed",
    "fix_summary",
    "fix_commit",
    "fixed_at",
}


def update_remake_feedback(feedback_id: str, **fields: Any) -> dict[str, Any]:
    init_remake_db()
    updates = {k: v for k, v in fields.items() if k in _ALLOWED_FEEDBACK_FIELDS}
    if "is_user_prompt_issue" in updates:
        updates["is_user_prompt_issue"] = 1 if updates["is_user_prompt_issue"] else 0
    if "needs_code_fix" in updates:
        updates["needs_code_fix"] = 1 if updates["needs_code_fix"] else 0
    if "is_fixed" in updates:
        updates["is_fixed"] = 1 if updates["is_fixed"] else 0
    updates["updated_at"] = utc_now_iso()
    assign = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [feedback_id]
    with _connect() as conn:
        cur = conn.execute(f"UPDATE remake_feedbacks SET {assign} WHERE feedback_id = ?", vals)
        conn.commit()
        if cur.rowcount == 0:
            raise FileNotFoundError(f"找不到问题反馈记录: {feedback_id}")
    return get_remake_feedback(feedback_id)


def count_feedbacks_in_status(status: str) -> int:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM remake_feedbacks WHERE status = ?",
            (status,),
        ).fetchone()
    return int(row["cnt"] if row else 0)


def claim_next_feedback(
    from_status: FeedbackStatus,
    to_status: FeedbackStatus,
    progress_text: str,
) -> dict[str, Any] | None:
    """原子认领最早一条待质检反馈单（FIFO）。"""
    init_remake_db()
    now = utc_now_iso()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT feedback_id FROM remake_feedbacks WHERE status = ? ORDER BY created_at ASC LIMIT 1",
            (from_status,),
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        fid = str(row["feedback_id"])
        conn.execute(
            "UPDATE remake_feedbacks SET status = ?, progress_text = ?, error_text = '', updated_at = ? WHERE feedback_id = ? AND status = ?",
            (to_status, progress_text, now, fid, from_status),
        )
        conn.commit()
    return get_remake_feedback(fid)


def save_feedback_diagnosis(
    feedback_id: str,
    *,
    category: str,
    is_user_prompt_issue: bool,
    summary: str,
    evidence: str = "",
    advice: str = "",
    confidence: str = "high",
    needs_code_fix: bool | None = None,
) -> dict[str, Any]:
    """写入质检 Bot 的结构化诊断结论并将反馈单推进至 resolved。"""
    clean_cat = (category or "").strip()
    if clean_cat not in FEEDBACK_CATEGORY_LABELS:
        clean_cat = "unknown"
    clean_summary = (summary or "").strip()[:600]
    if not clean_summary:
        raise ValueError("诊断结论摘要 summary 不能为空。")
    clean_conf = (confidence or "high").strip().lower()
    if clean_conf not in ("high", "medium", "low"):
        clean_conf = "medium"
    auto_code_fix = clean_cat in ("agent_plan_bug", "pipeline_bug")
    effective_code_fix = auto_code_fix if needs_code_fix is None else bool(needs_code_fix)
    return update_remake_feedback(
        feedback_id,
        status="resolved",
        progress_text="质检排查完成，已生成诊断报告",
        error_text="",
        root_cause_category=clean_cat,
        root_cause_confidence=clean_conf,
        is_user_prompt_issue=bool(is_user_prompt_issue),
        needs_code_fix=effective_code_fix,
        diagnosis_summary=clean_summary,
        evidence_detail=(evidence or "").strip()[:2000],
        actionable_advice=(advice or "").strip()[:1000],
    )


def mark_feedback_fixed(
    feedback_id: str,
    *,
    fix_summary: str = "",
    fix_commit: str = "",
    is_fixed: bool = True,
) -> dict[str, Any]:
    """标记或取消标记反馈工单为「系统已修复」，记录修复说明、提交号与生效时间（供前端展示与自动修复 Bot 回写）。"""
    fb = get_remake_feedback(feedback_id)
    if not is_fixed:
        return update_remake_feedback(
            feedback_id,
            is_fixed=False,
            fix_summary="",
            fix_commit="",
            fixed_at="",
        )
    clean_summary = (fix_summary or "").strip()[:600]
    if not clean_summary:
        raise ValueError("标记已修复时请填写修复说明 fix_summary，方便员工与管理员查看已修复的内容。")
    clean_commit = (fix_commit or "").strip()[:40]
    fixed_ts = fb.get("fixed_at") or utc_now_iso()
    return update_remake_feedback(
        feedback_id,
        is_fixed=True,
        fix_summary=clean_summary,
        fix_commit=clean_commit,
        fixed_at=fixed_ts,
    )


def mark_feedback_failed(feedback_id: str, reason: str) -> dict[str, Any]:
    clean_reason = (reason or "").strip()[:500] or "质检排查失败"
    return update_remake_feedback(
        feedback_id,
        status="failed",
        progress_text="质检排查异常（可点击重试）",
        error_text=clean_reason,
    )


def retry_remake_feedback(feedback_id: str) -> dict[str, Any]:
    fb = get_remake_feedback(feedback_id)
    if fb["status"] == "investigating":
        raise ValueError("该反馈正在排查中，无需重试。")
    return update_remake_feedback(
        feedback_id,
        status="queued_qa",
        progress_text="已重新加入质检队列，等待「成片质检员」排查...",
        error_text="",
        qa_session_id="",
    )


def delete_remake_feedback(feedback_id: str) -> None:
    fb = get_remake_feedback(feedback_id)
    if fb["status"] == "investigating":
        raise ValueError("该反馈正在质检排查中，暂不可删除。")
    with _connect() as conn:
        conn.execute("DELETE FROM remake_feedbacks WHERE feedback_id = ?", (feedback_id,))
        conn.commit()
    try:
        fb_dir = remake_job_dir(fb["job_id"]) / "feedback" / feedback_id
        if fb_dir.exists():
            shutil.rmtree(fb_dir, ignore_errors=True)
    except Exception:
        pass


def list_finished_feedbacks_with_open_sessions(limit: int = 50) -> list[dict[str, Any]]:
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM remake_feedbacks
            WHERE status != 'investigating'
              AND (qa_session_id LIKE 'ctx_%' OR qa_session_id LIKE 'term_%')
            ORDER BY updated_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_feedback_row_to_dict(r) for r in rows]


def fail_stale_investigating_feedbacks(timeout_sec: int) -> int:
    if timeout_sec <= 0:
        return 0
    init_remake_db()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    expired: list[str] = []
    with _connect() as conn:
        rows = conn.execute(
            "SELECT feedback_id, updated_at FROM remake_feedbacks WHERE status = 'investigating'"
        ).fetchall()
        for r in rows:
            try:
                upd = datetime.fromisoformat(str(r["updated_at"]))
                if upd.tzinfo is None:
                    upd = upd.replace(tzinfo=timezone.utc)
                if (now_dt - upd).total_seconds() >= timeout_sec:
                    expired.append(str(r["feedback_id"]))
            except ValueError:
                continue
        for fid in expired:
            conn.execute(
                """
                UPDATE remake_feedbacks
                SET status = 'failed',
                    progress_text = '质检排查超时（可点重试）',
                    error_text = ?,
                    updated_at = ?
                WHERE feedback_id = ? AND status = 'investigating'
                """,
                (
                    f"成片质检员超过 {timeout_sec}s 未回写诊断报告，已自动释放队列。",
                    now_iso,
                    fid,
                ),
            )
        conn.commit()
    return len(expired)


def get_feedback_stats(*, owner_user_id: str | None = None) -> dict[str, Any]:
    """统计反馈工单数量与 6 大归因分类分布（供管理员复盘及后续自动修复 Bot 巡检）。"""
    items = list_remake_feedbacks(owner_user_id=owner_user_id, limit=500)
    by_status: dict[str, int] = {"queued_qa": 0, "investigating": 0, "resolved": 0, "failed": 0}
    by_category: dict[str, int] = {k: 0 for k in FEEDBACK_CATEGORY_LABELS}
    user_prompt_count = 0
    code_fix_count = 0
    pending_code_fix_count = 0
    fixed_count = 0
    for it in items:
        st = it.get("status", "")
        if st in by_status:
            by_status[st] += 1
        cat = it.get("root_cause_category", "")
        if cat in by_category:
            by_category[cat] += 1
        if it.get("is_user_prompt_issue"):
            user_prompt_count += 1
        if it.get("needs_code_fix"):
            code_fix_count += 1
            if not it.get("is_fixed"):
                pending_code_fix_count += 1
        if it.get("is_fixed"):
            fixed_count += 1
    return {
        "total": len(items),
        "by_status": by_status,
        "by_category": by_category,
        "category_labels": FEEDBACK_CATEGORY_LABELS,
        "user_prompt_issue_count": user_prompt_count,
        "needs_code_fix_count": code_fix_count,
        "pending_code_fix_count": pending_code_fix_count,
        "fixed_count": fixed_count,
    }


# =====================================================================
# 自动修复运维员批次记录（remake_autofix_runs）与调度元信息
# =====================================================================


def get_remake_meta(key: str, default: str = "") -> str:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute("SELECT value FROM remake_meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_remake_meta(key: str, value: str) -> None:
    init_remake_db()
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO remake_meta (key, value) VALUES (?, ?)",
            (key, str(value)),
        )
        conn.commit()


def _autofix_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for json_col, out_key in (
        ("target_feedback_ids_json", "target_feedback_ids"),
        ("fixed_feedback_ids_json", "fixed_feedback_ids"),
    ):
        raw = d.pop(json_col, "[]") or "[]"
        try:
            parsed = json.loads(raw)
            d[out_key] = [str(x) for x in parsed] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            d[out_key] = []
    return d


def create_autofix_run(
    target_feedback_ids: list[str],
    *,
    trigger_source: str = "schedule",
    status: str = "running",
    summary: str = "",
    error_text: str = "",
) -> dict[str, Any]:
    init_remake_db()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_id = f"af_{ts}_{uuid.uuid4().hex[:6]}"
    now = utc_now_iso()
    finished = now if status in ("succeeded", "failed", "skipped") else ""
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO remake_autofix_runs (
                run_id, trigger_source, status, target_feedback_ids_json,
                fixed_feedback_ids_json, summary, error_text,
                created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, '[]', ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                (trigger_source or "schedule").strip()[:24],
                status,
                json.dumps(list(target_feedback_ids), ensure_ascii=False),
                (summary or "").strip()[:1000],
                (error_text or "").strip()[:1000],
                now,
                now,
                finished,
            ),
        )
        conn.commit()
    return get_autofix_run(run_id)


def get_autofix_run(run_id: str) -> dict[str, Any]:
    init_remake_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM remake_autofix_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到自动修复批次记录: {run_id}")
    return _autofix_row_to_dict(row)


def list_autofix_runs(
    *,
    status: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    init_remake_db()
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(200, int(limit))))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM remake_autofix_runs {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [_autofix_row_to_dict(r) for r in rows]


_ALLOWED_AUTOFIX_FIELDS = {
    "status",
    "fixed_feedback_ids_json",
    "session_id",
    "commit_sha",
    "summary",
    "error_text",
    "brief_rel",
    "finished_at",
}


def update_autofix_run(run_id: str, **fields: Any) -> dict[str, Any]:
    init_remake_db()
    if "fixed_feedback_ids" in fields:
        fids = fields.pop("fixed_feedback_ids") or []
        fields["fixed_feedback_ids_json"] = json.dumps([str(x) for x in fids], ensure_ascii=False)
    updates = {k: v for k, v in fields.items() if k in _ALLOWED_AUTOFIX_FIELDS}
    updates["updated_at"] = utc_now_iso()
    assign = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [run_id]
    with _connect() as conn:
        cur = conn.execute(f"UPDATE remake_autofix_runs SET {assign} WHERE run_id = ?", vals)
        conn.commit()
        if cur.rowcount == 0:
            raise FileNotFoundError(f"找不到自动修复批次记录: {run_id}")
    return get_autofix_run(run_id)


def finish_autofix_run(
    run_id: str,
    *,
    status: str,
    summary: str = "",
    commit_sha: str = "",
    fixed_feedback_ids: list[str] | None = None,
    error_text: str = "",
) -> dict[str, Any]:
    clean_st = (status or "failed").strip().lower()
    if clean_st not in ("succeeded", "failed", "skipped"):
        clean_st = "failed"
    return update_autofix_run(
        run_id,
        status=clean_st,
        summary=(summary or "").strip()[:1000],
        commit_sha=(commit_sha or "").strip()[:40],
        fixed_feedback_ids=fixed_feedback_ids or [],
        error_text=(error_text or "").strip()[:1000],
        finished_at=utc_now_iso(),
    )


def list_finished_autofix_runs_with_open_sessions(limit: int = 20) -> list[dict[str, Any]]:
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM remake_autofix_runs
            WHERE status != 'running'
              AND (session_id LIKE 'ctx_%' OR session_id LIKE 'term_%')
            ORDER BY updated_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_autofix_row_to_dict(r) for r in rows]


def fail_stale_autofix_runs(timeout_sec: int) -> int:
    if timeout_sec <= 0:
        return 0
    init_remake_db()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    expired: list[str] = []
    with _connect() as conn:
        rows = conn.execute(
            "SELECT run_id, updated_at FROM remake_autofix_runs WHERE status = 'running'"
        ).fetchall()
        for r in rows:
            try:
                upd = datetime.fromisoformat(str(r["updated_at"]))
                if upd.tzinfo is None:
                    upd = upd.replace(tzinfo=timezone.utc)
                if (now_dt - upd).total_seconds() >= timeout_sec:
                    expired.append(str(r["run_id"]))
            except ValueError:
                continue
        for rid in expired:
            conn.execute(
                """
                UPDATE remake_autofix_runs
                SET status = 'failed',
                    error_text = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (
                    f"自动修复运维员超过 {timeout_sec}s 未回写结果，已自动超时释放。",
                    now_iso,
                    now_iso,
                    rid,
                ),
            )
        conn.commit()
    return len(expired)
