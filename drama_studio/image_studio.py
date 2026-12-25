"""产品生图工坊（Ego Lite × Google Flow Nano Banana 3 电商套图自动化）：
- 基于产品原图 + 真实尺寸 + 核心卖点 + SKU 规格，自动规划 5 大电商套图提示词（主图 / 产品介绍 / 尺寸详情 / 适用场景 / SKU 变体）；
- 后台独立串行队列通过本机 Ego Lite (`ego-browser nodejs`) 驱动已登录的 Google Flow (`/image` 直出模式) 自动上传、设画幅与分辨率、生图并无损回传；
- 与双 RTX 5080 视频复刻队列完全解耦，不占用本地显卡；支持单张改词重抽、打包 ZIP 下载与一键存入共享产品库。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Literal
from urllib.parse import quote

from PIL import Image, ImageOps

from drama_studio import config
from drama_studio.remake_store import (
    IMAGE_EXTS,
    _connect,
    create_product,
    get_remake_meta,
    init_remake_db,
    set_remake_meta,
    utc_now_iso,
)

ImageStudioCategory = Literal["main", "intro", "dimensions", "scenarios", "sku"]
ImageStudioLanguage = Literal["en", "zh", "none"]
ImageStudioStatus = Literal["queued", "generating", "done", "failed", "needs_login"]

IMAGE_STUDIO_CATEGORY_META: dict[str, dict[str, str]] = {
    "main": {
        "label": "电商主图",
        "short": "主图",
        "default_aspect": "1:1",
        "default_thinking": "高",
        "desc": "高点击率影棚纯净主图，100% 锁死原产品模具与质感",
    },
    "intro": {
        "label": "产品介绍 / 卖点图",
        "short": "产品介绍",
        "default_aspect": "3:4",
        "default_thinking": "高",
        "desc": "电商卖点拆解信息图，清晰突出核心功能与材质优势",
    },
    "dimensions": {
        "label": "产品尺寸详情图",
        "short": "尺寸详情",
        "default_aspect": "1:1",
        "default_thinking": "高",
        "desc": "精准标注产品真实尺寸参数与日常比例参照",
    },
    "scenarios": {
        "label": "适用场景实拍图",
        "short": "适用场景",
        "default_aspect": "3:4",
        "default_thinking": "中",
        "desc": "居家/户外真实生活使用实景，高转化自然光感",
    },
    "sku": {
        "label": "SKU 规格变体图",
        "short": "SKU",
        "default_aspect": "1:1",
        "default_thinking": "中",
        "desc": "按颜色/套装规格生成统一机位与光影的标准 SKU 卡片",
    },
}

VALID_IMAGE_CATEGORIES = tuple(IMAGE_STUDIO_CATEGORY_META.keys())
VALID_ASPECT_RATIOS = ("auto", "1:1", "3:4", "4:5", "9:16", "16:9", "4:3")
_META_FLOW_PROJECT_URL = "flow_image_project_url"


def resolve_ego_browser_bin() -> str:
    """解析本机 ego-browser 可执行文件路径。"""
    candidates: list[str] = []
    if config.EGO_BROWSER_BIN:
        candidates.append(config.EGO_BROWSER_BIN)
    env_bin = os.getenv("EGO_BROWSER_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    for cand in candidates:
        p = Path(cand)
        if p.exists() and p.is_file():
            return str(p)
        found = shutil.which(cand)
        if found:
            return found
    found_default = shutil.which("ego-browser")
    if found_default:
        return found_default
    if sys.platform == "win32":
        for p in (
            Path(r"C:\Program Files\Citro Labs\ego lite\Application\ego-browser.exe"),
            Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "ego-lite" / "ego-browser.exe",
        ):
            if p.exists() and p.is_file():
                return str(p)
    return ""


def image_studio_job_dir(job_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    if not safe_id:
        raise ValueError(f"非法生图任务 ID: {job_id}")
    return config.IMAGE_STUDIO_DIR / safe_id


def ensure_image_studio_job_dirs(job_id: str) -> Path:
    root = image_studio_job_dir(job_id)
    for sub in ("input", "outputs"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def init_image_studio_db() -> None:
    """初始化产品生图 SQLite 表结构（幂等，复用 remake.db）。"""
    init_remake_db()
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS image_studio_jobs (
                job_id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL DEFAULT '',
                submitter TEXT NOT NULL DEFAULT '同事',
                product_id TEXT NOT NULL DEFAULT '',
                product_name TEXT NOT NULL,
                size_spec TEXT NOT NULL DEFAULT '',
                selling_points TEXT NOT NULL DEFAULT '',
                sku_specs TEXT NOT NULL DEFAULT '',
                target_language TEXT NOT NULL DEFAULT 'en',
                aspect_ratio TEXT NOT NULL DEFAULT 'auto',
                resolution TEXT NOT NULL DEFAULT '2K',
                categories_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'queued',
                progress_text TEXT NOT NULL DEFAULT '已提交，排队等待 Ego Lite 调用 Google Flow...',
                error_text TEXT NOT NULL DEFAULT '',
                source_image_rel TEXT NOT NULL DEFAULT '',
                flow_project_url TEXT NOT NULL DEFAULT '',
                items_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_img_studio_owner ON image_studio_jobs(owner_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_img_studio_status ON image_studio_jobs(status)")
        conn.commit()


def _prepare_flow_upload_jpeg(src: Path, dst: Path, max_side: int = 1536) -> Path:
    """将产品参考图转为高清轻量 RGB JPEG（≤1536px，约 150~300KB），避免 2~5MB 大 PNG 拖慢 Google Flow 上传。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(src) as raw:
            im = ImageOps.exif_transpose(raw)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (248, 248, 248, 255))
                bg.alpha_composite(rgba)
                rgb = bg.convert("RGB")
            else:
                rgb = im.convert("RGB")
            w, h = rgb.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                rgb = rgb.resize(
                    (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                    Image.Resampling.LANCZOS,
                )
            rgb.save(dst, format="JPEG", quality=92, optimize=True)
            return dst
    except Exception:
        shutil.copy2(src, dst)
        return dst


def _parse_list_lines(raw: str, max_items: int = 6) -> list[str]:
    if not (raw or "").strip():
        return []
    parts = re.split(r"[\r\n,，、;；]+", raw.strip())
    out: list[str] = []
    for p in parts:
        clean = p.strip()
        if clean and clean not in out:
            out.append(clean[:60])
        if len(out) >= max_items:
            break
    return out


def _language_typography_directive(target_language: str) -> str:
    if target_language == "zh":
        return (
            "All on-image headings, callout labels, and spec badges MUST be rendered in crisp, clean, "
            "accurate Simplified Chinese (简体中文) sans-serif e-commerce typography with zero typos or garbled strokes."
        )
    if target_language == "none":
        return (
            "Pure visual photography ONLY — STRICTLY ZERO text, ZERO letters, ZERO numbers, ZERO labels, "
            "and ZERO watermarks anywhere in the image."
        )
    return (
        "All on-image headings, callout labels, and spec badges MUST be rendered in crisp, clean, "
        "accurate modern English e-commerce sans-serif typography suitable for TikTok Shop and Amazon US, with zero typos."
    )


def build_ecommerce_image_plan(
    *,
    product_name: str,
    size_spec: str = "",
    selling_points: str = "",
    sku_specs: str = "",
    categories: list[str] | None = None,
    target_language: str = "en",
    aspect_ratio: str = "auto",
    resolution: str = "2K",
) -> list[dict[str, Any]]:
    """根据产品信息与所选类目，生成 5 大电商套图（主图/产品介绍/尺寸详情/适用场景/SKU）的结构化生图方案。"""
    clean_name = (product_name or "").strip() or "Featured Product"
    clean_size = (size_spec or "").strip()
    points = _parse_list_lines(selling_points, max_items=5)
    skus = _parse_list_lines(sku_specs, max_items=6)
    lang: ImageStudioLanguage = target_language if target_language in ("en", "zh", "none") else "en"  # type: ignore[assignment]
    res = "1K" if str(resolution or "2K").upper() == "1K" else "2K"
    chosen_cats = [c for c in (categories or list(VALID_IMAGE_CATEGORIES)) if c in IMAGE_STUDIO_CATEGORY_META]
    if not chosen_cats:
        chosen_cats = ["main"]

    def _pick_aspect(cat: str) -> str:
        if aspect_ratio and aspect_ratio != "auto" and aspect_ratio in VALID_ASPECT_RATIOS:
            return aspect_ratio
        return IMAGE_STUDIO_CATEGORY_META[cat]["default_aspect"]

    lock_clause = (
        "Strictly preserve 100% of the exact product mold, silhouette, proportions, surface grooves, material texture, "
        "and branding details from the attached reference product image without altering the physical design."
    )
    typo_clause = _language_typography_directive(lang)
    points_text = "; ".join(points) if points else "premium durable material, ergonomic practical design, daily convenience"
    size_text = clean_size or "accurate real-world compact hand-held proportions matching the reference product"

    items: list[dict[str, Any]] = []

    if "main" in chosen_cats:
        items.append(
            {
                "item_id": "main_01",
                "category": "main",
                "category_label": "电商主图",
                "title": f"{clean_name} · 影棚高转化主图",
                "aspect_ratio": _pick_aspect("main"),
                "resolution": res,
                "thinking": "高",
                "status": "pending",
                "output_rel": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": (
                    f"High-converting commercial e-commerce hero main product photograph of '{clean_name}'. "
                    f"{lock_clause} "
                    "Positioned at a flattering 3/4 hero angle centered with clean 15% breathing margin on a seamless "
                    "pure white to soft pearl-gray studio cyclorama backdrop. Crisp commercial softbox rim lighting, "
                    "authentic material sheen, realistic subtle contact shadow underneath. Ultra-sharp 85mm studio macro lens clarity, "
                    "pure product showcase, strictly zero text, zero badges, zero watermarks."
                ),
            }
        )

    if "intro" in chosen_cats:
        if lang == "none":
            intro_prompt = (
                f"Clean e-commerce product feature showcase composition for '{clean_name}'. {lock_clause} "
                f"Visually highlight its key advantages ({points_text}) through a crisp split-frame or clean studio hero "
                "with an inset macro texture close-up showing material craftsmanship and functional structure. "
                f"Bright airy commercial lighting, clean modern studio aesthetic. {typo_clause}"
            )
        else:
            intro_prompt = (
                f"Modern high-converting e-commerce product feature infographic poster for '{clean_name}'. {lock_clause} "
                f"Feature the crisp studio-lit product prominently with 3 to 4 neat, balanced minimalist callout badges and "
                f"clean vector icons clearly highlighting these exact selling points: {points_text}. "
                "Clean soft neutral studio background, generous whitespace, high-end TikTok Shop / Amazon A+ layout hierarchy, "
                f"no cluttered overlays. {typo_clause}"
            )
        items.append(
            {
                "item_id": "intro_01",
                "category": "intro",
                "category_label": "产品介绍",
                "title": f"{clean_name} · 核心卖点介绍图",
                "aspect_ratio": _pick_aspect("intro"),
                "resolution": res,
                "thinking": "高",
                "status": "pending",
                "output_rel": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": intro_prompt,
            }
        )

    if "dimensions" in chosen_cats:
        if lang == "none":
            dim_prompt = (
                f"Clean e-commerce scale comparison photograph of '{clean_name}' ({size_text}). {lock_clause} "
                "Show the product placed neatly beside a realistic adult human hand on a clean light studio tabletop "
                "so buyers can immediately judge its true real-world physical size at a glance. Soft natural daylight, "
                f"realistic proportions, crisp detail. {typo_clause}"
            )
        else:
            dim_prompt = (
                f"Precision e-commerce product dimension and size specification chart for '{clean_name}'. {lock_clause} "
                f"Display the product in a clean straight-on orthographic studio view on a light neutral background, "
                f"annotated with ultra-clean thin dark-gray technical dimension arrows accurately stating ONLY this exact "
                f"real specification: '{size_text}' (do not invent conflicting numbers). Include a subtle realistic scale cue "
                f"(such as an adult hand silhouette or clean tabletop proportion) that faithfully matches '{size_text}'. "
                f"Ultra-neat Amazon / TikTok Shop specification sheet layout. {typo_clause}"
            )
        items.append(
            {
                "item_id": "dimensions_01",
                "category": "dimensions",
                "category_label": "尺寸详情",
                "title": f"{clean_name} · 产品尺寸详情图",
                "aspect_ratio": _pick_aspect("dimensions"),
                "resolution": res,
                "thinking": "高",
                "status": "pending",
                "output_rel": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": dim_prompt,
            }
        )

    if "scenarios" in chosen_cats:
        items.append(
            {
                "item_id": "scenarios_01",
                "category": "scenarios",
                "category_label": "适用场景",
                "title": f"{clean_name} · 居家真实使用场景",
                "aspect_ratio": _pick_aspect("scenarios"),
                "resolution": res,
                "thinking": "中",
                "status": "pending",
                "output_rel": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": (
                    f"Authentic real-life lifestyle photograph of '{clean_name}' ({size_text}) in active everyday home use "
                    f"(highlighting {points_text}). {lock_clause} "
                    "Placed in a bright sunlit modern Scandinavian living room with warm natural wood tones and soft window light. "
                    "Natural candid framing, realistic shallow depth of field, authentic DSLR / iPhone natural low-saturation color "
                    "science, subtle real lens grain, zero plastic AI sheen, zero text, zero watermarks."
                ),
            }
        )
        items.append(
            {
                "item_id": "scenarios_02",
                "category": "scenarios",
                "category_label": "适用场景",
                "title": f"{clean_name} · 户外/互动体验场景",
                "aspect_ratio": _pick_aspect("scenarios"),
                "resolution": res,
                "thinking": "中",
                "status": "pending",
                "output_rel": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": (
                    f"Authentic candid outdoor / interactive lifestyle photograph featuring '{clean_name}' ({size_text}) "
                    f"being enjoyed naturally in warm afternoon sunlight ({points_text}). {lock_clause} "
                    "Keep exact true-to-life physical size relative to hands, pets, or surroundings. Natural documentary photography "
                    "look with crisp focus on the product, creamy realistic background bokeh, authentic colors, zero over-saturation, "
                    "zero text, zero watermarks."
                ),
            }
        )

    if "sku" in chosen_cats:
        sku_targets = skus if skus else ["标准单品装"]
        for idx, sku_name in enumerate(sku_targets, start=1):
            label_clause = (
                "Pure clean white-background SKU photo with strictly zero text or badges."
                if lang == "none"
                else (
                    f"Add a clean minimalist corner SKU pill badge showing '{sku_name}'. {typo_clause}"
                    if len(sku_targets) > 1 or sku_name != "标准单品装"
                    else "Pure clean studio SKU catalog photo with zero clutter or text."
                )
            )
            variant_instruction = (
                f"Generate the exact '{sku_name}' variant/colorway/pack edition while keeping 100% identical product mold, "
                "camera angle, scale, soft studio lighting, and seamless light-gray/white catalog backdrop as the reference product."
                if sku_name != "标准单品装"
                else "Generate a spotless, centered e-commerce catalog SKU photo on a uniform light neutral studio backdrop with identical camera angle, scale, and soft contact shadow."
            )
            items.append(
                {
                    "item_id": f"sku_{idx:02d}",
                    "category": "sku",
                    "category_label": "SKU",
                    "title": f"{clean_name} · SKU（{sku_name}）",
                    "aspect_ratio": _pick_aspect("sku"),
                    "resolution": res,
                    "thinking": "中",
                    "status": "pending",
                    "output_rel": "",
                    "width": 0,
                    "height": 0,
                    "error": "",
                    "prompt": (
                        f"Standardized e-commerce SKU catalog photograph for '{clean_name}' — variant: '{sku_name}'. "
                        f"{lock_clause} {variant_instruction} "
                        f"Sharp studio detail, consistent framing with ~68% canvas occupancy. {label_clause}"
                    ),
                }
            )

    return items


def _job_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for col, key in (("categories_json", "categories"), ("items_json", "items")):
        raw = d.pop(col, "[]") or "[]"
        try:
            parsed = json.loads(raw)
            d[key] = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            d[key] = []
    items = d["items"]
    d["items_total"] = len(items)
    d["items_done"] = sum(1 for it in items if isinstance(it, dict) and it.get("status") == "done")
    return d


def create_image_studio_job(
    source_image_src: Path,
    *,
    owner_user_id: str,
    submitter: str,
    product_name: str,
    product_id: str = "",
    size_spec: str = "",
    selling_points: str = "",
    sku_specs: str = "",
    categories: list[str] | None = None,
    target_language: str = "en",
    aspect_ratio: str = "auto",
    resolution: str = "2K",
) -> dict[str, Any]:
    """创建一条产品套图生图任务并写入 SQLite 队列。"""
    init_image_studio_db()
    clean_name = (product_name or "").strip()[:60]
    if not clean_name:
        raise ValueError("请填写产品名称。")
    if not source_image_src.exists() or not source_image_src.is_file():
        raise ValueError("找不到产品参考图文件。")

    chosen_cats = [c for c in (categories or list(VALID_IMAGE_CATEGORIES)) if c in IMAGE_STUDIO_CATEGORY_META]
    if not chosen_cats:
        raise ValueError("请至少勾选 1 种要生成的电商套图类型。")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = f"img_{ts}_{uuid.uuid4().hex[:6]}"
    root = ensure_image_studio_job_dirs(job_id)

    ext = source_image_src.suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ".png"
    orig_dest = root / "input" / f"product{ext}"
    shutil.copy2(source_image_src, orig_dest)
    _prepare_flow_upload_jpeg(orig_dest, root / "input" / "product_flow.jpg")

    clean_lang = target_language if target_language in ("en", "zh", "none") else "en"
    clean_aspect = aspect_ratio if aspect_ratio in VALID_ASPECT_RATIOS else "auto"
    clean_res = "1K" if str(resolution or "2K").upper() == "1K" else "2K"

    items = build_ecommerce_image_plan(
        product_name=clean_name,
        size_spec=size_spec,
        selling_points=selling_points,
        sku_specs=sku_specs,
        categories=chosen_cats,
        target_language=clean_lang,
        aspect_ratio=clean_aspect,
        resolution=clean_res,
    )

    now = utc_now_iso()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO image_studio_jobs (
                job_id, owner_user_id, submitter, product_id, product_name,
                size_spec, selling_points, sku_specs, target_language,
                aspect_ratio, resolution, categories_json, status,
                progress_text, error_text, source_image_rel, flow_project_url,
                items_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, '', ?, ?, ?)
            """,
            (
                job_id,
                (owner_user_id or "").strip(),
                (submitter or "同事").strip()[:24],
                (product_id or "").strip()[:40],
                clean_name,
                (size_spec or "").strip()[:100],
                (selling_points or "").strip()[:500],
                (sku_specs or "").strip()[:400],
                clean_lang,
                clean_aspect,
                clean_res,
                json.dumps(chosen_cats, ensure_ascii=False),
                "queued",
                f"已提交（共 {len(items)} 张），排队等待 Ego Lite 调用 Google Flow...",
                f"input/{orig_dest.name}",
                json.dumps(items, ensure_ascii=False),
                now,
                now,
            ),
        )
        conn.commit()
    return get_image_studio_job(job_id)


def get_image_studio_job(job_id: str) -> dict[str, Any]:
    init_image_studio_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM image_studio_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(f"找不到产品生图任务: {job_id}")
    return _job_row_to_dict(row)


def list_image_studio_jobs(
    *,
    owner_user_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    init_image_studio_db()
    clauses: list[str] = []
    params: list[Any] = []
    if owner_user_id is not None:
        clauses.append("owner_user_id = ?")
        params.append(owner_user_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(500, int(limit))))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM image_studio_jobs {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [_job_row_to_dict(r) for r in rows]


_ALLOWED_IMG_JOB_FIELDS = {
    "status",
    "progress_text",
    "error_text",
    "flow_project_url",
    "items_json",
}


def update_image_studio_job(job_id: str, **fields: Any) -> dict[str, Any]:
    init_image_studio_db()
    if "items" in fields:
        items_val = fields.pop("items")
        fields["items_json"] = json.dumps(items_val, ensure_ascii=False)
    updates = {k: v for k, v in fields.items() if k in _ALLOWED_IMG_JOB_FIELDS}
    updates["updated_at"] = utc_now_iso()
    assign = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [job_id]
    with _connect() as conn:
        cur = conn.execute(f"UPDATE image_studio_jobs SET {assign} WHERE job_id = ?", vals)
        conn.commit()
        if cur.rowcount == 0:
            raise FileNotFoundError(f"找不到产品生图任务: {job_id}")
    return get_image_studio_job(job_id)


def claim_next_image_studio_job() -> dict[str, Any] | None:
    """原子认领最早一条 queued 状态的生图任务（FIFO）。"""
    init_image_studio_db()
    now = utc_now_iso()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT job_id FROM image_studio_jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        jid = str(row["job_id"])
        conn.execute(
            """
            UPDATE image_studio_jobs
            SET status = 'generating',
                progress_text = '正在拉起 Ego Lite 连接 Google Flow (Nano Banana 3)...',
                error_text = '',
                updated_at = ?
            WHERE job_id = ? AND status = 'queued'
            """,
            (now, jid),
        )
        conn.commit()
    return get_image_studio_job(jid)


def recover_interrupted_image_studio_jobs() -> int:
    """服务重启时恢复中断的生图任务（已生成的图片自动断点跳过不重算）。"""
    init_image_studio_db()
    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            UPDATE image_studio_jobs
            SET status = 'queued',
                progress_text = '服务重启，已重新排队续跑未完成图片...',
                updated_at = ?
            WHERE status = 'generating'
            """,
            (now,),
        )
        conn.commit()
        return cur.rowcount


def retry_image_studio_job(job_id: str) -> dict[str, Any]:
    job = get_image_studio_job(job_id)
    if job["status"] == "generating":
        raise ValueError("该生图任务正在运行中，无需重试。")
    items = list(job.get("items") or [])
    for it in items:
        if it.get("status") != "done":
            it["status"] = "pending"
            it["error"] = ""
    return update_image_studio_job(
        job_id,
        status="queued",
        progress_text="已重新加入 Ego Lite 生图队列（已完成图片将自动跳过）...",
        error_text="",
        items=items,
    )


def regenerate_image_studio_item(
    job_id: str,
    item_id: str,
    *,
    prompt: str | None = None,
    aspect_ratio: str | None = None,
) -> dict[str, Any]:
    """对单张生成图改词或原词重抽（仅重跑这一张，其他已完成的套图永久保留）。"""
    job = get_image_studio_job(job_id)
    if job["status"] == "generating":
        raise ValueError("该任务正在生图中，请稍等本批完成后再单张重抽。")
    items = list(job.get("items") or [])
    target = next((it for it in items if it.get("item_id") == item_id), None)
    if target is None:
        raise FileNotFoundError(f"找不到生图子项: {item_id}")
    if prompt is not None and prompt.strip():
        target["prompt"] = prompt.strip()[:2000]
    if aspect_ratio and aspect_ratio in VALID_ASPECT_RATIOS and aspect_ratio != "auto":
        target["aspect_ratio"] = aspect_ratio
    old_rel = str(target.get("output_rel") or "").strip()
    if old_rel:
        old_p = (image_studio_job_dir(job_id) / old_rel).resolve()
        if image_studio_job_dir(job_id).resolve() in old_p.parents and old_p.exists():
            old_p.unlink(missing_ok=True)
    target["status"] = "pending"
    target["output_rel"] = ""
    target["error"] = ""
    return update_image_studio_job(
        job_id,
        status="queued",
        progress_text=f"已排队重生成「{target.get('title') or item_id}」...",
        error_text="",
        items=items,
    )


def save_image_item_to_library(
    job_id: str,
    item_id: str,
    *,
    name: str = "",
    category: str = "",
    size_spec: str = "",
) -> dict[str, Any]:
    """将生成好的产品主图 / SKU 图一键存入共享产品库（供视频复刻工作台直接复用）。"""
    job = get_image_studio_job(job_id)
    target = next((it for it in (job.get("items") or []) if it.get("item_id") == item_id), None)
    if target is None:
        raise FileNotFoundError(f"找不到生图子项: {item_id}")
    out_rel = str(target.get("output_rel") or "").strip()
    if not out_rel:
        raise ValueError("该图片尚未生成完成，无法存入产品库。")
    img_path = (image_studio_job_dir(job_id) / out_rel).resolve()
    if image_studio_job_dir(job_id).resolve() not in img_path.parents or not img_path.is_file():
        raise FileNotFoundError("找不到已生成的图片文件。")
    final_name = (name or "").strip() or str(target.get("title") or job.get("product_name") or "生成产品图")[:40]
    final_size = (size_spec or "").strip() or str(job.get("size_spec") or "").strip()
    return create_product(
        image_src=img_path,
        name=final_name,
        category=(category or "").strip() or "AI产品图",
        size_spec=final_size,
    )


def build_image_job_zip_bytes(job_id: str) -> tuple[bytes, str]:
    """将任务中所有已生成的高清套图打包成内存 ZIP 返回。"""
    job = get_image_studio_job(job_id)
    root = image_studio_job_dir(job_id).resolve()
    buf = io.BytesIO()
    added = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, it in enumerate(job.get("items") or [], start=1):
            rel = str(it.get("output_rel") or "").strip()
            if not rel:
                continue
            p = (root / rel).resolve()
            if root in p.parents and p.is_file():
                safe_title = re.sub(r'[\\/:*?"<>|\s]+', "_", str(it.get("title") or it.get("item_id") or f"img_{idx}")).strip("_")
                zf.write(p, arcname=f"{idx:02d}_{safe_title}{p.suffix or '.png'}")
                added += 1
    if added == 0:
        raise ValueError("当前任务尚无已生成的图片可供打包下载。")
    safe_prod = re.sub(r'[\\/:*?"<>|\s]+', "_", str(job.get("product_name") or job_id)).strip("_")
    return buf.getvalue(), f"{safe_prod}_套图_{added}张.zip"


def delete_image_studio_job(job_id: str) -> None:
    job = get_image_studio_job(job_id)
    if job["status"] == "generating":
        raise ValueError("该生图任务正在运行中，暂不可删除。")
    with _connect() as conn:
        conn.execute("DELETE FROM image_studio_jobs WHERE job_id = ?", (job_id,))
        conn.commit()
    shutil.rmtree(image_studio_job_dir(job_id), ignore_errors=True)


def get_image_studio_status() -> dict[str, Any]:
    ego_bin = resolve_ego_browser_bin()
    queued = len(list_image_studio_jobs(status="queued", limit=100))
    generating = len(list_image_studio_jobs(status="generating", limit=20))
    return {
        "ready": bool(ego_bin),
        "ego_browser_bin": ego_bin,
        "engine": "Ego Lite × Google Flow (Nano Banana 3)",
        "queued_count": queued,
        "generating_count": generating,
        "categories": IMAGE_STUDIO_CATEGORY_META,
    }


def _path_to_file_uri(p: Path) -> str:
    posix = p.resolve().as_posix()
    # 百分号编码中文路径字符，保留驱动器冒号与斜杠，保证 ESM import('file:///...') 100% 合法
    encoded = quote(posix, safe="/:")
    return f"file:///{encoded.lstrip('/')}"


def _sync_progress_file_into_db(job_id: str, progress_path: Path, root: Path) -> dict[str, Any] | None:
    if not progress_path.exists():
        return None
    try:
        raw = json.loads(progress_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    job = get_image_studio_job(job_id)
    items = list(job.get("items") or [])
    res_map = raw.get("results") if isinstance(raw.get("results"), dict) else {}
    for it in items:
        iid = str(it.get("item_id") or "")
        info = res_map.get(iid)
        if not isinstance(info, dict):
            continue
        st = str(info.get("status") or "").strip()
        if st:
            it["status"] = st
        out_p = str(info.get("output_path") or "").strip()
        if out_p:
            try:
                resolved_out = Path(out_p).resolve()
                rel = resolved_out.relative_to(root.resolve()).as_posix()
                it["output_rel"] = rel
                # 读取实际落盘的 =s0 原图真实像素尺寸（而非前端网格 512px 缩略图尺寸）
                if resolved_out.is_file():
                    try:
                        with Image.open(resolved_out) as im_out:
                            it["width"], it["height"] = im_out.size
                    except Exception:
                        pass
            except ValueError:
                pass
        if not it.get("width") and info.get("width"):
            it["width"] = int(info["width"])
        if not it.get("height") and info.get("height"):
            it["height"] = int(info["height"])
        it["error"] = str(info.get("error") or "")

    upd_fields: dict[str, Any] = {
        "items": items,
        "progress_text": str(raw.get("message") or job.get("progress_text") or ""),
    }
    proj_url = str(raw.get("project_url") or "").strip()
    if proj_url:
        upd_fields["flow_project_url"] = proj_url
        set_remake_meta(_META_FLOW_PROJECT_URL, proj_url)
    update_image_studio_job(job_id, **upd_fields)
    return raw


def run_image_studio_job(job_id: str, *, ego_bin: str | None = None) -> dict[str, Any]:
    """执行单条产品套图任务：写 flow_run_spec.json → 拉起 ego-browser nodejs 驱动 Google Flow → 实时回传并落盘。"""
    exe = (ego_bin if ego_bin is not None else resolve_ego_browser_bin()).strip()
    if not exe:
        return update_image_studio_job(
            job_id,
            status="failed",
            progress_text="未找到本机 ego-browser 可执行文件",
            error_text="未找到 ego-browser（Ego Lite），请先安装 Ego Lite 或在 .env 中配置 EGO_BROWSER_BIN。",
        )

    runner_script = (config.ROOT_DIR / "scripts" / "ego_flow_image_runner.mjs").resolve()
    if not runner_script.exists():
        return update_image_studio_job(
            job_id,
            status="failed",
            progress_text="缺少 Google Flow 自动化脚本",
            error_text=f"找不到自动化脚本: {runner_script}",
        )

    job = get_image_studio_job(job_id)
    root = ensure_image_studio_job_dirs(job_id).resolve()
    flow_ref = root / "input" / "product_flow.jpg"
    if not flow_ref.exists():
        orig = root / str(job.get("source_image_rel") or "input/product.png")
        _prepare_flow_upload_jpeg(orig, flow_ref)

    progress_path = root / "flow_progress.json"
    progress_path.unlink(missing_ok=True)
    outputs_dir = root / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    saved_proj = get_remake_meta(_META_FLOW_PROJECT_URL, "") or config.FLOW_IMAGE_PROJECT_URL
    spec_items: list[dict[str, Any]] = []
    for it in job.get("items") or []:
        iid = str(it.get("item_id") or "")
        out_abs = (outputs_dir / f"{iid}.png").resolve()
        spec_items.append(
            {
                "item_id": iid,
                "category": it.get("category", "main"),
                "title": it.get("title", iid),
                "aspect_ratio": it.get("aspect_ratio", "1:1"),
                "resolution": it.get("resolution", job.get("resolution", "2K")),
                "thinking": it.get("thinking", "中"),
                "prompt": it.get("prompt", ""),
                "output_abs": out_abs.as_posix(),
                "output_rel": it.get("output_rel", ""),
                "skip_existing": it.get("status") == "done" and out_abs.exists(),
            }
        )

    spec_path = root / "flow_run_spec.json"
    spec_payload = {
        "job_id": job_id,
        "project_url": saved_proj,
        "progress_path": progress_path.as_posix(),
        "output_dir": outputs_dir.as_posix(),
        "resolution": job.get("resolution", "2K"),
        "reference_images": [flow_ref.as_posix()],
        "items": spec_items,
    }
    spec_path.write_text(json.dumps(spec_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 按 ego-browser Windows PowerShell 规范生成纯 UTF-8 入口 .mjs（避免 -e 多行/中文参数转义问题）
    entry_path = root / "flow_entry.mjs"
    runner_uri = _path_to_file_uri(runner_script)
    entry_code = (
        f'import {{ runFlowImageBatch }} from "{runner_uri}";\n'
        f'const res = await runFlowImageBatch({json.dumps(spec_path.as_posix())}, {{ taskSpace, listTaskSpaces }});\n'
        f'console.log("FLOW_BATCH_RESULT:" + JSON.stringify(res));\n'
    )
    entry_path.write_text(entry_code, encoding="utf-8")
    entry_uri = _path_to_file_uri(entry_path)

    cmd = [exe, "nodejs", "-e", f"await import('{entry_uri}')"]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    timeout_sec = max(120, int(config.IMAGE_STUDIO_JOB_TIMEOUT_SEC))
    deadline = time.monotonic() + timeout_sec
    timed_out = False
    while proc.poll() is None:
        _sync_progress_file_into_db(job_id, progress_path, root)
        if time.monotonic() >= deadline:
            timed_out = True
            proc.kill()
            break
        time.sleep(2.0)

    stdout, stderr = proc.communicate(timeout=15)
    final_prog = _sync_progress_file_into_db(job_id, progress_path, root) or {}
    latest = get_image_studio_job(job_id)

    if timed_out:
        return update_image_studio_job(
            job_id,
            status="failed",
            progress_text="Google Flow 批量生图超时",
            error_text=f"执行超过 {timeout_sec}s 未完成，已终止；已生成的图片已保留，可点重试继续生成剩余图片。",
        )

    phase = str(final_prog.get("phase") or "").strip()
    if phase == "needs_login":
        msg = str(final_prog.get("message") or "Google Flow 需要登录或手动完成人机验证")
        return update_image_studio_job(
            job_id,
            status="needs_login",
            progress_text="等待在 Ego Lite 完成登录/验证",
            error_text=msg,
        )

    done_n = latest["items_done"]
    total_n = latest["items_total"]
    if done_n == total_n and total_n > 0:
        return update_image_studio_job(
            job_id,
            status="done",
            progress_text=f"全部 {total_n} 张电商套图生成完成（Google Flow · Nano Banana 3）",
            error_text="",
        )
    if done_n > 0:
        return update_image_studio_job(
            job_id,
            status="done",
            progress_text=f"已生成 {done_n}/{total_n} 张套图（部分单张失败可点击该图重试）",
            error_text="",
        )

    err_detail = str(final_prog.get("message") or "").strip()
    if not err_detail:
        err_detail = (stderr or stdout or f"ego-browser exit code {proc.returncode}").strip()[-400:]
    return update_image_studio_job(
        job_id,
        status="failed",
        progress_text="Google Flow 生图失败（可点击重试）",
        error_text=err_detail[:600],
    )


def _try_acquire_img_lock(lock_path: Path) -> IO[bytes] | None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def _release_img_lock(fh: IO[bytes] | None) -> None:
    if fh is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


class ImageStudioWorkerManager:
    """独立串行后台调度器（专注 Ego Lite × Google Flow 生图，与视频 GPU 渲染完全解耦）。"""

    def __init__(self, poll_interval_sec: float = 2.0) -> None:
        self.poll_interval_sec = poll_interval_sec
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock_fh: IO[bytes] | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if self._lock_fh is None:
            self._lock_fh = _try_acquire_img_lock(config.IMAGE_STUDIO_DIR / ".image_worker.lock")
            if self._lock_fh is None:
                return
        recover_interrupted_image_studio_jobs()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="image-studio-flow-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._thread = None
        _release_img_lock(self._lock_fh)
        self._lock_fh = None

    def trigger(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            job = claim_next_image_studio_job()
            if job is not None:
                try:
                    run_image_studio_job(job["job_id"])
                except Exception as exc:
                    try:
                        update_image_studio_job(
                            job["job_id"],
                            status="failed",
                            progress_text="产品生图执行异常",
                            error_text=str(exc)[:500],
                        )
                    except Exception:
                        pass
                continue
            self._wake.wait(timeout=self.poll_interval_sec)
            self._wake.clear()


image_studio_worker = ImageStudioWorkerManager()
