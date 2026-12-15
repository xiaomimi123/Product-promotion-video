"""局域网复刻任务 SQLite 状态库、目录协议与提示词方案 Schema。"""

from __future__ import annotations

import json
import re
import shutil
import socket
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from drama_studio import config

RemakeMode = Literal["swap", "remix"]
RemakeJobStatus = Literal[
    "queued_preprocess",
    "preprocessing",
    "waiting_analysis",
    "queued_render",
    "generating",
    "compositing",
    "done",
    "failed",
]

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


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
    # 1. macOS 优先读取 en0 / en1 物理网卡地址
    for iface in ("en0", "en1", "en2"):
        try:
            proc = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            ip = proc.stdout.strip()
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


def init_remake_db() -> None:
    """初始化 SQLite 表结构（幂等），并在产品库为空时自动导入已有产品图。"""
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
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_products (
                product_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remake_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.commit()
    _seed_initial_products_once()


_LEGACY_FRIENDLY_NAMES: dict[str, tuple[str, str]] = {
    "product_A_saucer_ball_blue_6led": ("蓝色6灯飞碟球", "宠物玩具"),
    "product_A_saucer_ball_red_3led": ("红色3灯飞碟球", "宠物玩具"),
    "product_B_jumping_ball_orange": ("橙色智能跳跳球", "宠物玩具"),
    "product_B_jumping_ball_scene": ("智能跳跳球场景图", "宠物玩具"),
}


def _seed_initial_products_once() -> None:
    """首次初始化时，把已有目录里的产品图自动迁入产品库并赋予可读中文名（仅执行一次）。"""
    with _connect() as conn:
        seeded = conn.execute(
            "SELECT value FROM remake_meta WHERE key = 'products_seeded'"
        ).fetchone()
        if seeded is not None:
            return
        now = utc_now_iso()
        sources = [config.PRODUCTS_DIR, config.LEGACY_PRODUCTS_DIR]
        seen_names: set[str] = set()
        for folder in sources:
            if not folder.exists() or not folder.is_dir():
                continue
            for p in sorted(folder.iterdir()):
                if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                    continue
                if p.stem in seen_names:
                    continue
                seen_names.add(p.stem)
                pid = f"prod_{uuid.uuid4().hex[:8]}"
                ext = p.suffix.lower()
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


def list_products() -> list[dict[str, Any]]:
    """列出产品库全部产品（按创建时间倒序）。"""
    init_remake_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM remake_products ORDER BY created_at DESC"
        ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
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
    return dict(row)


def resolve_product_image(product_id: str) -> Path | None:
    try:
        item = get_product(product_id)
    except FileNotFoundError:
        return None
    target = (config.PRODUCTS_DIR / item["filename"]).resolve()
    if config.PRODUCTS_DIR.resolve() not in target.parents or not target.is_file():
        return None
    return target


def create_product(
    image_src: Path,
    name: str,
    category: str = "",
) -> dict[str, Any]:
    """新增一个产品到公司共享产品库。"""
    init_remake_db()
    clean_name = (name or "").strip()[:40]
    if not clean_name:
        raise ValueError("请填写产品名称。")
    ext = image_src.suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ".png"
    pid = f"prod_{uuid.uuid4().hex[:8]}"
    dest_name = f"{pid}{ext}"
    shutil.copy2(image_src, config.PRODUCTS_DIR / dest_name)
    now = utc_now_iso()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO remake_products (product_id, name, category, filename, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (pid, clean_name, (category or "").strip()[:24], dest_name, now, now),
        )
        conn.commit()
    return get_product(pid)


def update_product(
    product_id: str,
    name: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """修改产品库中的名称或分类。"""
    item = get_product(product_id)
    new_name = item["name"] if name is None else name.strip()[:40]
    if not new_name:
        raise ValueError("产品名称不能为空。")
    new_cat = item["category"] if category is None else category.strip()[:24]
    with _connect() as conn:
        conn.execute(
            "UPDATE remake_products SET name = ?, category = ?, updated_at = ? WHERE product_id = ?",
            (new_name, new_cat, utc_now_iso(), product_id),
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


def remake_job_dir(job_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    if not safe_id:
        raise ValueError(f"非法任务 ID: {job_id}")
    return config.REMAKE_JOBS_DIR / safe_id


def ensure_remake_job_dirs(job_id: str) -> Path:
    root = remake_job_dir(job_id)
    for sub in ("input", "source_shots", "frames", "assets", "generated_shots", "output"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    root = remake_job_dir(d["job_id"])
    d["has_plan"] = (root / "plan.json").exists()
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
    product_image_src: Path,
    title: str = "",
    submitter: str = "同事",
    mode: RemakeMode = "swap",
    note: str = "",
    save_to_product_library: bool = False,
) -> dict[str, Any]:
    """创建一条新的复刻任务，复制输入素材并写入 SQLite 队列。"""
    init_remake_db()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"rm_{ts}_{uuid.uuid4().hex[:6]}"
    root = ensure_remake_job_dirs(job_id)

    ref_ext = reference_video_src.suffix.lower() or ".mp4"
    ref_dest = root / "input" / f"reference{ref_ext}"
    shutil.copy2(reference_video_src, ref_dest)

    prod_ext = product_image_src.suffix.lower() or ".png"
    prod_dest = root / "input" / f"product{prod_ext}"
    shutil.copy2(product_image_src, prod_dest)
    # 同步留一份默认位置到 assets/product_clean.<ext>，方便无文字原图直接复用
    clean_dest = root / "assets" / f"product_clean{prod_ext}"
    shutil.copy2(product_image_src, clean_dest)

    if save_to_product_library:
        safe_stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", product_image_src.stem).strip("_") or f"prod_{uuid.uuid4().hex[:6]}"
        lib_dest = config.PRODUCTS_DIR / f"{safe_stem}{prod_ext}"
        if not lib_dest.exists():
            shutil.copy2(product_image_src, lib_dest)

    clean_title = (title or "").strip() or reference_video_src.stem[:40] or f"复刻任务 {job_id}"
    clean_submitter = (submitter or "").strip()[:24] or "同事"
    clean_mode: RemakeMode = "remix" if mode == "remix" else "swap"
    now = utc_now_iso()

    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO remake_jobs (
                job_id, title, submitter, mode, note, status, progress_text,
                reference_video_rel, product_image_rel, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                f"input/{prod_dest.name}",
                now,
                now,
            ),
        )
        conn.commit()
    return get_remake_job(job_id)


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
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM remake_jobs {where} ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, min(500, int(limit))))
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
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    updates["updated_at"] = utc_now_iso()
    sets = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [job_id]
    with _connect() as conn:
        cur = conn.execute(f"UPDATE remake_jobs SET {sets} WHERE job_id = ?", values)
        conn.commit()
        if cur.rowcount == 0:
            raise FileNotFoundError(f"找不到复刻任务: {job_id}")
    return get_remake_job(job_id)


def claim_next_job(from_status: RemakeJobStatus, to_status: RemakeJobStatus, progress_text: str) -> dict[str, Any] | None:
    """原子认领最早一条处于 from_status 的任务。"""
    init_remake_db()
    now = utc_now_iso()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT job_id FROM remake_jobs WHERE status = ? ORDER BY created_at ASC LIMIT 1",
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
    return get_remake_job(jid)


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
    return recovered


def save_remake_plan(job_id: str, plan: RemakePlan, queue_render: bool = True) -> dict[str, Any]:
    """校验并保存 plan.json，默认立刻推进到副机渲染队列。"""
    job = get_remake_job(job_id)
    if plan.job_id != job_id:
        plan.job_id = job_id
    enabled_shots = [s for s in plan.shots if s.enabled]
    if not enabled_shots:
        raise ValueError("plan.json 中至少需要 1 个启用的镜头（enabled=true）。")

    root = ensure_remake_job_dirs(job_id)
    for shot in enabled_shots:
        src = (root / shot.source_video).resolve()
        if root.resolve() not in src.parents or not src.exists():
            raise FileNotFoundError(f"镜头 {shot.shot_id} 的源视频不存在: {shot.source_video}")
        if not shot.prompt.strip():
            raise ValueError(f"镜头 {shot.shot_id} 的提示词为空。")
        if not shot.reference_images:
            raise ValueError(f"镜头 {shot.shot_id} 至少需要 1 张 reference_images。")

    plan_path = root / "plan.json"
    tmp = plan_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(plan.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(plan_path)

    if queue_render:
        return update_remake_job(
            job_id,
            mode=plan.mode,
            status="queued_render",
            progress_text=f"本机分析写词完成（共 {len(enabled_shots)} 镜），排队等待副机生成...",
            error_text="",
            shots_total=len(enabled_shots),
            shots_done=0,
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
    """重试失败任务：有 plan.json 则断点续跑副机生成，否则重跑切镜。"""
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
    shutil.rmtree(remake_job_dir(job_id), ignore_errors=True)
