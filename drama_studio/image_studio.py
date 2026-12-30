"""产品生图工坊（Ego Lite × Google Flow Nano Banana 3 电商套图自动化）：
- 基于产品原图 + 真实尺寸 + 核心卖点 + SKU 规格，自动规划 5 大电商套图提示词（主图 / 产品介绍 / 尺寸详情 / 适用场景 / SKU 变体）；
- 后台独立串行队列通过本机 Ego Lite (`ego-browser nodejs`) 驱动已登录的 Google Flow (`/image` 直出模式) 自动上传、设画幅与分辨率、生图并无损回传；
- 与双 RTX 5080 视频复刻队列完全解耦，不占用本地显卡；支持单张改词重抽、打包 ZIP 下载与一键存入共享产品库。
"""

from __future__ import annotations

import io
import json
import math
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
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Literal
from urllib.parse import quote

from PIL import Image, ImageOps

from drama_studio import config
from drama_studio.remake_store import (
    IMAGE_EXTS,
    _connect,
    create_product,
    init_remake_db,
    utc_now_iso,
)

ImageStudioCategory = Literal["main", "multiview", "intro", "dimensions", "scenarios", "sku", "zh_to_en"]
ImageStudioMode = Literal["suite", "zh_to_en"]
MultiviewStyle = Literal["ortho_4", "iso_4"]
ImageStudioLanguage = Literal["en", "zh", "none"]
ImageStudioStatus = Literal["queued", "generating", "done", "failed", "needs_login"]

DEFAULT_SELECTED_IMAGE_CATEGORIES: tuple[str, ...] = ("main", "intro", "dimensions", "scenarios", "sku")

IMAGE_STUDIO_CATEGORY_META: dict[str, dict[str, str]] = {
    "main": {
        "label": "电商主图",
        "short": "主图",
        "default_aspect": "1:1",
        "default_thinking": "高",
        "desc": "高点击率影棚纯净主图，100% 锁死原产品模具与质感",
    },
    "multiview": {
        "label": "3D多角度四视图（选配）",
        "short": "3D四视图",
        "default_aspect": "1:1",
        "default_thinking": "高",
        "desc": "纯白底 2×2 正交多角度主图（正视/左视/背视/右视），可选一键切分 4 张单视角",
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
    "zh_to_en": {
        "label": "1688/中文图直转英文版",
        "short": "中图转英",
        "default_aspect": "1:1",
        "default_thinking": "高",
        "desc": "保留原图产品模具与排版构图，将国内主图/详情图全部中文原地译为欧美电商英文",
    },
}

VALID_IMAGE_CATEGORIES = tuple(IMAGE_STUDIO_CATEGORY_META.keys())
VALID_MULTIVIEW_STYLES = ("ortho_4", "iso_4")
VALID_ASPECT_RATIOS = ("auto", "1:1", "3:4", "4:5", "9:16", "16:9", "4:3")
_PIL_FORMAT_TO_EXT = {
    "JPEG": ".jpg",
    "JPG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}


def _flow_ref_filename(job_id: str, extra_idx: int = 0, tag: str = "") -> str:
    """为每个生图任务生成全局唯一的参考图上传文件名，彻底杜绝 Google Flow 素材库同名串图。"""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", job_id) or "job"
    if tag:
        clean_tag = re.sub(r"[^a-zA-Z0-9_-]", "", tag)
        return f"ref_{safe}_{clean_tag}.jpg"
    if extra_idx > 0:
        return f"ref_{safe}_extra{int(extra_idx)}.jpg"
    return f"ref_{safe}.jpg"


_FLOW_NATIVE_ASPECT_RATIOS: tuple[tuple[str, float], ...] = (
    ("1:1", 1.0),
    ("4:5", 4.0 / 5.0),
    ("3:4", 3.0 / 4.0),
    ("9:16", 9.0 / 16.0),
    ("4:3", 4.0 / 3.0),
    ("16:9", 16.0 / 9.0),
)


def snap_aspect_ratio_for_dimensions(width: int, height: int) -> str:
    """根据原图真实宽高自动吸附到最接近的 Google Flow 原生画幅比例，确保主图与竖版详情图不变形。"""
    if width <= 0 or height <= 0:
        return "1:1"
    ratio = max(0.2, min(5.0, float(width) / float(height)))
    best_name = "1:1"
    best_dist = 999.0
    for name, target in _FLOW_NATIVE_ASPECT_RATIOS:
        dist = abs(math.log(ratio / target))
        if dist < best_dist:
            best_dist = dist
            best_name = name
    return best_name


def slice_ultra_tall_detail_image(
    src_path: Path,
    out_dir: Path,
    *,
    stem_prefix: str = "zh_slice",
    max_slices: int = 5,
    tall_ratio_threshold: float = 2.35,
) -> list[tuple[Path, int, int, bool]]:
    """检测阿里巴巴/1688 超长拼接详情条漫图（高宽比 > 2.35）：
    - 普通单屏主图/详情图原样返回 [(src_path, w, h, False)]；
    - 超长拼接图自动寻找行间浅色留白/低梯度分隔带，无损切分为多张约 3:4 单屏图，避免文字被压成蚂蚁大小。
    """
    import numpy as np

    with Image.open(src_path) as raw:
        im = ImageOps.exif_transpose(raw)
        w, h = im.size
        if w <= 0 or h <= 0 or (float(h) / float(w)) <= tall_ratio_threshold or max_slices <= 1:
            return [(src_path, max(1, w), max(1, h), False)]
        rgb = im.convert("RGB")

    gray = np.asarray(rgb.convert("L"), dtype=np.float32)
    row_std = np.std(gray, axis=1)
    row_dy = np.zeros(h, dtype=np.float32)
    if h > 1:
        row_dy[1:] = np.mean(np.abs(gray[1:] - gray[:-1]), axis=1)
    raw_energy = row_std + 1.6 * row_dy
    # 7 行滑动平均，精准定位两屏之间的干净背景留白带
    kernel = np.ones(7, dtype=np.float32) / 7.0
    smooth_energy = np.convolve(raw_energy, kernel, mode="same")

    target_h = max(240, int(round(w * 4.0 / 3.0)))
    cut_points: list[int] = [0]
    cur_y = 0
    while (h - cur_y) > int(round(target_h * 1.42)) and (len(cut_points) < max_slices):
        win_lo = min(h - 64, cur_y + int(round(target_h * 0.68)))
        win_hi = min(h - max(120, int(round(target_h * 0.42))), cur_y + int(round(target_h * 1.32)))
        if win_hi <= win_lo + 8:
             fallback_y = min(h - 64, cur_y + target_h)
             if fallback_y <= cur_y + 64:
                 break
             best_y = fallback_y
        else:
            best_y = win_lo + int(np.argmin(smooth_energy[win_lo:win_hi]))
        cut_points.append(best_y)
        cur_y = best_y
    cut_points.append(h)

    out_dir.mkdir(parents=True, exist_ok=True)
    slices: list[tuple[Path, int, int, bool]] = []
    for idx in range(len(cut_points) - 1):
        y0, y1 = cut_points[idx], cut_points[idx + 1]
        if y1 - y0 < 48:
            continue
        crop = rgb.crop((0, y0, w, y1))
        out_p = (out_dir / f"{stem_prefix}_p{idx + 1:02d}.jpg").resolve()
        crop.save(out_p, format="JPEG", quality=94, optimize=True)
        slices.append((out_p, crop.width, crop.height, True))
    return slices or [(src_path, w, h, False)]


def _normalize_saved_image_extension(file_path: Path) -> tuple[Path, int, int]:
    """校验已落盘图片的真实编码格式（如 Google Flow =s0 原图实为 JPEG），修正扩展名以匹配文件头并返回真实宽高。"""
    resolved = file_path.resolve()
    width, height = 0, 0
    real_ext = ""
    with Image.open(resolved) as im:
        width, height = im.size
        fmt = str(im.format or "").upper()
        real_ext = _PIL_FORMAT_TO_EXT.get(fmt, "")
    if real_ext and resolved.suffix.lower() != real_ext:
        target = resolved.with_suffix(real_ext)
        if target != resolved:
            target.unlink(missing_ok=True)
            resolved.replace(target)
            resolved = target
    return resolved, width, height


_ZH_SIZE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("拍扁飞碟约", "flattened ~"),
    ("拍扁约", "flattened ~"),
    ("成年人单手可握", "fits in one adult hand"),
    ("成年人掌心大小", "adult palm-sized"),
    ("套在成年人手掌上的手偶大小", "adult hand-puppet size"),
    ("矿泉水瓶大小", "water-bottle size"),
    ("约乒乓球大小", "approx. ping-pong ball size"),
    ("乒乓球大小", "ping-pong ball size"),
    ("直径约", "Diameter ~"),
    ("直径", "Diameter "),
    ("长约", "Length ~"),
    ("长度", "Length "),
    ("宽约", "Width ~"),
    ("宽度", "Width "),
    ("高约", "Height ~"),
    ("高度", "Height "),
    ("厚约", "Thickness ~"),
    ("厚度", "Thickness "),
    ("深约", "Depth ~"),
    ("深度", "Depth "),
    ("净重", "Net Weight "),
    ("重约", "Weight ~"),
    ("重量", "Weight "),
    ("厘米", " cm"),
    ("毫米", " mm"),
    ("英寸", " in"),
    ("千克", " kg"),
    ("公斤", " kg"),
)


def format_size_spec_for_language(size_spec: str, target_language: str) -> str:
    """将用户填写的产品尺寸按目标画面语言规范化，防止英文海报/尺寸图直接印出『直径5.5cm』等中文。"""
    clean = (size_spec or "").strip()
    if not clean:
        return ""
    if target_language != "en":
        return clean
    out = clean
    out = out.replace("（", " (").replace("）", ")").replace("，", ", ").replace("；", "; ").replace("：", ": ")
    for zh, en in _ZH_SIZE_REPLACEMENTS:
        out = out.replace(zh, en)
    out = re.sub(r"(?<![a-zA-Z])长\s*(\d)", r"L \1", out)
    out = re.sub(r"(?<![a-zA-Z])宽\s*(\d)", r"W \1", out)
    out = re.sub(r"(?<![a-zA-Z])高\s*(\d)", r"H \1", out)
    out = re.sub(r"(?<![a-zA-Z])厚\s*(\d)", r"T \1", out)
    out = re.sub(r"(?<![a-zA-Z])重\s*(\d)", r"Weight \1", out)
    out = re.sub(r"约\s*(\d)", r"~\1", out)
    out = re.sub(r"(\d)\s*克(?![a-zA-Z])", r"\1 g", out)
    out = re.sub(r"\s{2,}", " ", out).strip(" ,;")
    return out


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
        existing_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(image_studio_jobs)").fetchall()
        }
        for col_name, col_def in (
            ("multiview_style", "TEXT NOT NULL DEFAULT 'ortho_4'"),
            ("back_detail_notes", "TEXT NOT NULL DEFAULT ''"),
            ("extra_images_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("studio_mode", "TEXT NOT NULL DEFAULT 'suite'"),
            ("clean_watermarks", "INTEGER NOT NULL DEFAULT 1"),
            ("unit_system", "TEXT NOT NULL DEFAULT 'dual'"),
        ):
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE image_studio_jobs ADD COLUMN {col_name} {col_def}")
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
    multiview_style: str = "ortho_4",
    back_detail_notes: str = "",
    extra_ref_count: int = 0,
) -> list[dict[str, Any]]:
    """根据产品信息与所选类目，生成电商套图（主图 / 可选3D多角度四视图 / 产品介绍 / 尺寸详情 / 适用场景 / SKU）的结构化生图方案。"""
    clean_name = (product_name or "").strip() or "Featured Product"
    clean_size = (size_spec or "").strip()
    clean_back_notes = (back_detail_notes or "").strip()[:300]
    mv_style: MultiviewStyle = "iso_4" if multiview_style == "iso_4" else "ortho_4"
    points = _parse_list_lines(selling_points, max_items=5)
    skus = _parse_list_lines(sku_specs, max_items=6)
    lang: ImageStudioLanguage = target_language if target_language in ("en", "zh", "none") else "en"  # type: ignore[assignment]
    res = "1K" if str(resolution or "2K").upper() == "1K" else "2K"
    chosen_cats = [c for c in (categories or list(DEFAULT_SELECTED_IMAGE_CATEGORIES)) if c in IMAGE_STUDIO_CATEGORY_META]
    if not chosen_cats:
        chosen_cats = ["main"]

    def _pick_aspect(cat: str) -> str:
        if aspect_ratio and aspect_ratio != "auto" and aspect_ratio in VALID_ASPECT_RATIOS:
            return aspect_ratio
        return IMAGE_STUDIO_CATEGORY_META[cat]["default_aspect"]

    lock_clause = (
        "Strictly preserve 100% of the exact physical 3D product mold, silhouette, proportions, surface grooves, "
        "LED/functional details, material texture, and authentic design from the attached reference product image — "
        "HOWEVER, completely strip and remove any overlaid dimension lines, rulers, measurement arrows, text captions, "
        "badges, or watermarks that exist on the reference image."
    )
    typo_clause = _language_typography_directive(lang)
    points_text = "; ".join(points) if points else "premium durable material, ergonomic practical design, daily convenience"
    formatted_size = format_size_spec_for_language(clean_size, lang)
    size_text = formatted_size or "accurate real-world compact hand-held proportions matching the reference product"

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
                "completed_at": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": (
                    f"High-converting commercial e-commerce hero main product photograph of '{clean_name}'. "
                    f"{lock_clause} "
                    "Positioned at a flattering 3/4 hero angle centered with clean 15% breathing margin on a seamless "
                    "pure white to soft pearl-gray studio cyclorama backdrop. Crisp commercial softbox rim lighting, "
                    "authentic material sheen, realistic subtle contact shadow underneath. Ultra-sharp 85mm studio macro lens clarity, "
                    "pure product showcase, strictly zero text, zero dimension lines, zero badges, zero watermarks."
                ),
            }
        )

    if "multiview" in chosen_cats:
        multi_ref_clause = (
            "Multiple reference photos of this exact same product from different angles are attached — combine them faithfully "
            "so the front, side profiles, and rear view accurately reflect the true physical 3D object. "
            if extra_ref_count > 0
            else ""
        )
        back_notes_clause = (
            f"For the side and rear/back views, strictly follow these real physical structure details: {clean_back_notes}. "
            if clean_back_notes
            else ""
        )
        if mv_style == "iso_4":
            quadrant_layout = (
                "Arrange a clean, balanced 2x2 four-angle 3D product turnaround sheet on a single pure solid white (#FFFFFF) canvas: "
                "Top-Left quadrant: straight-on 0° Front View; "
                "Top-Right quadrant: elevated 45° three-quarter 3D isometric hero view clearly revealing top and side dimensionality; "
                "Bottom-Left quadrant: straight-on 90° Side Profile View showing exact side thickness and contour; "
                "Bottom-Right quadrant: straight-on 180° Rear / Back View showing the authentic back structure."
            )
            mv_title = f"{clean_name} · 3D多角度立体四视图"
        else:
            quadrant_layout = (
                "Arrange a precision e-commerce 2x2 four-view orthographic 3D turnaround product sheet on a single pure solid white (#FFFFFF) canvas: "
                "Top-Left quadrant: straight-on 0° Front View facing directly forward; "
                "Top-Right quadrant: straight-on 90° Left Side Profile View showing exact side depth, thickness, and base contour; "
                "Bottom-Left quadrant: straight-on 180° Rear / Back View facing directly away, showing the true back of the product; "
                "Bottom-Right quadrant: straight-on 270° Right Side Profile View (exact opposite side profile matching the left profile in height and proportions)."
            )
            mv_title = f"{clean_name} · 3D正交多角度四视图"

        items.append(
            {
                "item_id": "multiview_01",
                "category": "multiview",
                "category_label": "3D四视图",
                "multiview_style": mv_style,
                "use_all_refs": True,
                "title": mv_title,
                "aspect_ratio": "1:1",
                "resolution": res,
                "thinking": "高",
                "status": "pending",
                "output_rel": "",
                "completed_at": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": (
                    f"Commercial 3D multi-angle orthographic turnaround product showcase main image of '{clean_name}'. "
                    f"{lock_clause} {multi_ref_clause}{back_notes_clause}"
                    f"{quadrant_layout} "
                    "All 4 views MUST share the exact same orthographic focal length, camera elevation, studio softbox lighting, "
                    "material color, and 100% identical physical scale — top edges and bottom bases aligned horizontally across each row, "
                    "centered cleanly in each of the 4 quadrants with generous pure-white (#FFFFFF) open spacing and soft natural contact shadows underneath. "
                    "In the 180° rear/back view, render the authentic back side of the physical 3D object (NEVER duplicate front faces, front eyes, "
                    "or front-only buttons onto the back). Strictly ZERO dividing grid lines, ZERO box borders, ZERO text labels, "
                    "ZERO dimension arrows, and ZERO watermarks."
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
            lang_translate_hint = (
                "Translate the product title and all selling-point callouts into natural, idiomatic English (strictly zero Chinese characters anywhere on the poster)."
                if lang == "en"
                else "产品主标题与所有卖点标签统一使用地道简练的简体中文电商排版。"
            )
            intro_prompt = (
                f"Modern high-converting e-commerce product feature infographic poster for '{clean_name}'. {lock_clause} "
                f"Feature the crisp studio-lit product prominently with 3 to 4 neat, balanced minimalist callout badges and "
                f"clean vector icons clearly highlighting these key selling points: {points_text}. "
                "Clean soft neutral studio background, generous whitespace, high-end TikTok Shop / Amazon A+ layout hierarchy, "
                f"no cluttered overlays. {lang_translate_hint} {typo_clause}"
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
                "completed_at": "",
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
            dim_lang_rule = (
                f"Render ALL dimension labels, unit words, and scale notes strictly in clean English matching '{size_text}' "
                "(translate any non-English measurement words into English such as 'Diameter: 5.5 cm', while keeping the exact numeric values; strictly ZERO Chinese characters on the chart)."
                if lang == "en"
                else f"所有尺寸标注箭头与比例参照说明统一使用清晰规范的简体中文（严格标注真实参数：{size_text}，不得虚构冲突数字）。"
            )
            dim_prompt = (
                f"Precision e-commerce product dimension and size specification chart for '{clean_name}'. {lock_clause} "
                f"Display the product in a clean straight-on orthographic studio view on a light neutral background, "
                f"annotated with ultra-clean thin dark-gray technical dimension arrows accurately presenting ONLY the real "
                f"specification ({size_text}, never invent conflicting numbers). Include a subtle realistic scale cue "
                f"(such as an adult hand silhouette or clean tabletop proportion) that faithfully matches ({size_text}). "
                f"Ultra-neat Amazon / TikTok Shop specification sheet layout. {dim_lang_rule} {typo_clause}"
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
                "completed_at": "",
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
                "completed_at": "",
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
                "completed_at": "",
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
            if lang == "none" or (len(sku_targets) == 1 and sku_name == "标准单品装"):
                label_clause = (
                    "Pure clean studio SKU catalog photograph with strictly ZERO text, ZERO badges, ZERO dimension lines, and ZERO bottom captions."
                )
            elif lang == "en":
                label_clause = (
                    f"Place ONLY one compact minimalist top-left corner pill badge translating '{sku_name}' into concise natural English "
                    "(e.g., 'Blue · 1 Pack'); strictly NO dimension arrows, NO rulers, NO bottom product title text, and ZERO Chinese characters. "
                    f"{typo_clause}"
                )
            else:
                label_clause = (
                    f"仅在左上角放置一枚极简清爽的规格胶囊角标「{sku_name}」，严禁保留或添加任何尺寸标尺线、箭头或底部多余文字。{typo_clause}"
                )
            variant_instruction = (
                f"Generate the exact '{sku_name}' variant/colorway/pack edition while keeping 100% identical physical product mold, "
                "camera angle, scale, soft studio lighting, and spotless seamless pure white/pearl-gray catalog backdrop."
                if sku_name != "标准单品装"
                else "Generate a spotless, centered e-commerce catalog SKU photo on a uniform pure white/pearl-gray studio backdrop with clean contact shadow."
            )
            items.append(
                {
                    "item_id": f"sku_{idx:02d}",
                    "category": "sku",
                    "category_label": "SKU",
                    "title": f"{clean_name} · SKU（{sku_name}）",
                    "aspect_ratio": _pick_aspect("sku"),
                    "resolution": res,
                    "thinking": "高",
                    "status": "pending",
                    "output_rel": "",
                    "completed_at": "",
                    "width": 0,
                    "height": 0,
                    "error": "",
                    "prompt": (
                        f"Standardized e-commerce SKU catalog photograph for '{clean_name}' — variant: '{sku_name}'. "
                        f"{lock_clause} {variant_instruction} "
                        f"Sharp studio detail, consistent centered framing with ~68% canvas occupancy. {label_clause}"
                    ),
                }
            )

    return items


def build_zh_to_en_image_plan(
    *,
    product_name: str,
    prepared_sources: list[dict[str, Any]],
    glossary_notes: str = "",
    size_spec: str = "",
    aspect_ratio: str = "auto",
    resolution: str = "2K",
    clean_watermarks: bool = True,
    unit_system: str = "dual",
) -> list[dict[str, Any]]:
    """为阿里巴巴/1688 国内中文主图与详情图生成 1:1 保留产品模具与排版构图的原地英文版生图方案。"""
    clean_name = (product_name or "").strip() or "E-Commerce Product"
    res = "1K" if str(resolution or "2K").upper() == "1K" else "2K"
    clean_glossary = re.sub(r"\s+", " ", (glossary_notes or "").strip())[:320]
    formatted_size = format_size_spec_for_language(size_spec, "en")

    if unit_system == "metric":
        unit_clause = (
            "Preserve the exact original numeric measurements on the chart/image and translate only the Chinese unit words "
            "into standard English abbreviations (e.g., 厘米 -> cm, 毫米 -> mm, 克 -> g, 千克 -> kg, 英寸 -> in). "
            "NEVER alter or invent conflicting numbers."
        )
    else:
        unit_clause = (
            "For any physical dimensions, sizes, capacities, or weights shown on the image, keep the exact original metric numbers "
            "and present buyer-friendly US/UK English units (adding accurate inch/oz conversions in parentheses where helpful, "
            "e.g., '5.5 cm (2.2 in)', '65 g (2.3 oz)' — NEVER invent conflicting measurements)."
        )

    watermark_clause = (
        "Cleanly remove any semi-transparent domestic marketplace watermarks (such as 1688, Alibaba, Taobao store watermarks/logos) "
        "and irrelevant domestic promotional stickers (such as '厂家直销', '包邮', '新品爆款', '跨店满减'), inpainting the underlying background seamlessly. "
        if clean_watermarks
        else ""
    )
    context_parts: list[str] = [f"Product context: '{clean_name}'."]
    if formatted_size:
        context_parts.append(f"Verified product specification: {formatted_size}.")
    if clean_glossary:
        context_parts.append(f"Preferred English terminology / translation notes: {clean_glossary}.")
    context_clause = " ".join(context_parts)

    items: list[dict[str, Any]] = []
    for idx, src in enumerate(prepared_sources, start=1):
        chosen_aspect = (
            aspect_ratio
            if (aspect_ratio and aspect_ratio != "auto" and aspect_ratio in VALID_ASPECT_RATIOS)
            else str(src.get("aspect_ratio") or "1:1")
        )
        was_sliced = bool(src.get("was_sliced"))
        label = str(src.get("label") or f"原图{idx:02d}").strip()
        items.append(
            {
                "item_id": f"zhen_{idx:02d}",
                "category": "zh_to_en",
                "category_label": "长图分段转英" if was_sliced else "中文图转英文",
                "title": f"{clean_name} · {label}（英文版）",
                "aspect_ratio": chosen_aspect,
                "resolution": res,
                "thinking": "高",
                "status": "pending",
                "source_rel": str(src.get("source_rel") or ""),
                "flow_ref_rel": str(src.get("flow_ref_rel") or ""),
                "was_sliced": was_sliced,
                "output_rel": "",
                "completed_at": "",
                "width": 0,
                "height": 0,
                "error": "",
                "prompt": (
                    "Localize and translate the attached Chinese e-commerce product main/detail image into a native, high-converting "
                    "US/UK English e-commerce product graphic suitable for TikTok Shop and Amazon US. "
                    f"{context_clause} "
                    "1) STRICT VISUAL & LAYOUT LOCK: Preserve 100% of the exact physical 3D product mold, silhouette, colors, material textures, "
                    "studio/scene lighting, background composition, infographic callout boxes, comparison grids, feature icons, and dimension pointer arrows "
                    "from the attached reference image. "
                    "2) COMPLETE IN-PLACE ENGLISH TRANSLATION: Detect EVERY Simplified or Traditional Chinese heading, subheading, feature badge, "
                    "icon caption, comparison table cell, and specification label in the image, and replace each one in-place with natural, idiomatic, "
                    "concise commercial English copy matching the original font hierarchy, text color contrast, alignment, and visual balance. "
                    f"{unit_clause} {watermark_clause}"
                    "3) ZERO CHINESE RESIDUE: Render crisp, modern sans-serif English e-commerce typography with zero spelling errors and "
                    "STRICTLY ZERO remaining Chinese characters (汉字) anywhere in the entire image."
                ),
            }
        )
    return items


def _job_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for col, key in (
        ("categories_json", "categories"),
        ("items_json", "items"),
        ("extra_images_json", "extra_image_rels"),
    ):
        raw = d.pop(col, "[]") or "[]"
        try:
            parsed = json.loads(raw)
            d[key] = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            d[key] = []
    d["multiview_style"] = str(d.get("multiview_style") or "ortho_4")
    d["back_detail_notes"] = str(d.get("back_detail_notes") or "")
    d["studio_mode"] = str(d.get("studio_mode") or "suite")
    d["clean_watermarks"] = bool(d.get("clean_watermarks", 1))
    d["unit_system"] = str(d.get("unit_system") or "dual")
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
    multiview_style: str = "ortho_4",
    back_detail_notes: str = "",
    extra_reference_images: list[Path] | None = None,
    studio_mode: str = "suite",
    zh_source_images: list[tuple[Path, str]] | None = None,
    clean_watermarks: bool = True,
    unit_system: str = "dual",
) -> dict[str, Any]:
    """创建一条产品套图生图任务（或 1688 中文图批量直转英文版任务）并写入 SQLite 队列。"""
    init_image_studio_db()
    clean_mode: ImageStudioMode = "zh_to_en" if (studio_mode == "zh_to_en" or categories == ["zh_to_en"]) else "suite"
    clean_name = (product_name or "").strip()[:60]
    if not clean_name and clean_mode == "zh_to_en":
        first_lbl = (zh_source_images[0][1] if zh_source_images else source_image_src.stem) or "跨境产品"
        clean_name = first_lbl.strip()[:60] or "跨境产品"
    if not clean_name:
        raise ValueError("请填写产品名称。")
    if not source_image_src.exists() or not source_image_src.is_file():
        raise ValueError("找不到产品参考图文件。")

    if clean_mode == "zh_to_en":
        chosen_cats = ["zh_to_en"]
    else:
        chosen_cats = [
            c for c in (categories or list(DEFAULT_SELECTED_IMAGE_CATEGORIES)) if c in IMAGE_STUDIO_CATEGORY_META and c != "zh_to_en"
        ]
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
    _prepare_flow_upload_jpeg(orig_dest, root / "input" / _flow_ref_filename(job_id))

    clean_lang = "en" if clean_mode == "zh_to_en" else (target_language if target_language in ("en", "zh", "none") else "en")
    clean_aspect = aspect_ratio if aspect_ratio in VALID_ASPECT_RATIOS else "auto"
    clean_res = "1K" if str(resolution or "2K").upper() == "1K" else "2K"
    clean_mv_style = "iso_4" if multiview_style == "iso_4" else "ortho_4"
    clean_back_notes = (back_detail_notes or "").strip()[:300]
    clean_unit = "metric" if unit_system == "metric" else "dual"
    clean_wm_int = 1 if clean_watermarks else 0

    extra_rels: list[str] = []
    if clean_mode == "zh_to_en":
        raw_zh_list = list(zh_source_images or [])
        if not raw_zh_list:
            raw_zh_list = [(source_image_src, source_image_src.stem or "图01")]
        valid_zh = [(p, lbl) for p, lbl in raw_zh_list if p is not None and p.exists() and p.is_file()][:10]
        if not valid_zh:
            valid_zh = [(orig_dest, "图01")]

        prepared_sources: list[dict[str, Any]] = []
        seq_idx = 0
        max_total_slices = 12
        for img_i, (zh_p, raw_lbl) in enumerate(valid_zh, start=1):
            if len(prepared_sources) >= max_total_slices:
                break
            base_lbl = re.sub(r"\s+", " ", (raw_lbl or f"图{img_i:02d}").strip())[:28] or f"图{img_i:02d}"
            rem_slots = max(1, max_total_slices - len(prepared_sources))
            sliced_parts = slice_ultra_tall_detail_image(
                zh_p,
                root / "input" / "slices_tmp",
                stem_prefix=f"raw_{img_i:02d}",
                max_slices=min(5, rem_slots),
            )
            for part_i, (part_path, pw, ph, was_sliced) in enumerate(sliced_parts, start=1):
                if len(prepared_sources) >= max_total_slices:
                    break
                seq_idx += 1
                p_ext = part_path.suffix.lower() if part_path.suffix.lower() in IMAGE_EXTS else ".jpg"
                saved_src = root / "input" / f"zh_src_{seq_idx:02d}{p_ext}"
                shutil.copy2(part_path, saved_src)
                flow_name = _flow_ref_filename(job_id, tag=f"zh{seq_idx:02d}")
                _prepare_flow_upload_jpeg(saved_src, root / "input" / flow_name)
                part_label = f"{base_lbl}-分段{part_i}" if was_sliced else (base_lbl if len(valid_zh) > 1 else "主图/详情图")
                prepared_sources.append(
                    {
                        "label": part_label,
                        "source_rel": f"input/{saved_src.name}",
                        "flow_ref_rel": f"input/{flow_name}",
                        "aspect_ratio": snap_aspect_ratio_for_dimensions(pw, ph),
                        "was_sliced": was_sliced,
                    }
                )
        shutil.rmtree(root / "input" / "slices_tmp", ignore_errors=True)
        items = build_zh_to_en_image_plan(
            product_name=clean_name,
            prepared_sources=prepared_sources,
            glossary_notes=selling_points,
            size_spec=size_spec,
            aspect_ratio=clean_aspect,
            resolution=clean_res,
            clean_watermarks=bool(clean_watermarks),
            unit_system=clean_unit,
        )
    else:
        valid_extras = [p for p in (extra_reference_images or []) if p is not None and p.exists() and p.is_file()][:2]
        for idx, ex_src in enumerate(valid_extras, start=1):
            ex_ext = ex_src.suffix.lower()
            if ex_ext not in IMAGE_EXTS:
                ex_ext = ".png"
            ex_dest = root / "input" / f"extra_{idx}{ex_ext}"
            shutil.copy2(ex_src, ex_dest)
            _prepare_flow_upload_jpeg(ex_dest, root / "input" / _flow_ref_filename(job_id, extra_idx=idx))
            extra_rels.append(f"input/{ex_dest.name}")

        items = build_ecommerce_image_plan(
            product_name=clean_name,
            size_spec=size_spec,
            selling_points=selling_points,
            sku_specs=sku_specs,
            categories=chosen_cats,
            target_language=clean_lang,
            aspect_ratio=clean_aspect,
            resolution=clean_res,
            multiview_style=clean_mv_style,
            back_detail_notes=clean_back_notes,
            extra_ref_count=len(extra_rels),
        )

    now = utc_now_iso()
    init_msg = (
        f"已提交（共 {len(items)} 张中文图转英文版），排队等待 Ego Lite 调用 Google Flow..."
        if clean_mode == "zh_to_en"
        else f"已提交（共 {len(items)} 张），排队等待 Ego Lite 调用 Google Flow..."
    )
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO image_studio_jobs (
                job_id, owner_user_id, submitter, product_id, product_name,
                size_spec, selling_points, sku_specs, target_language,
                aspect_ratio, resolution, categories_json,
                multiview_style, back_detail_notes, extra_images_json,
                studio_mode, clean_watermarks, unit_system,
                status, progress_text, error_text, source_image_rel, flow_project_url,
                items_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, '', ?, ?, ?)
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
                clean_mv_style,
                clean_back_notes,
                json.dumps(extra_rels, ensure_ascii=False),
                clean_mode,
                clean_wm_int,
                clean_unit,
                "queued",
                init_msg,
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
    params.append(max(1, min(2000, int(limit))))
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


AVG_SEC_PER_FLOW_IMAGE = 32.0
FLOW_PROJECT_SETUP_SEC = 12.0
EXPRESS_SMALL_JOB_MAX_ITEMS = 2
ANTI_STARVATION_WAIT_SEC = 600.0

_RR_SEQ_COUNTER = 0
_OWNER_LAST_SERVED_SEQ: dict[tuple[str, str], int] = {}


def _next_rr_seq() -> int:
    global _RR_SEQ_COUNTER
    _RR_SEQ_COUNTER += 1
    return _RR_SEQ_COUNTER


def _build_owner_last_served_map(conn: sqlite3.Connection) -> dict[str, int]:
    """构建每位员工最近一次被调度服务的先后序号（从未跑过的员工为 -1 最优先，严格实现 N 人公平轮转 A->B->C->A）。"""
    db_k = str(config.IMAGE_STUDIO_DIR.resolve())
    rows = conn.execute(
        """
        SELECT owner_user_id FROM image_studio_jobs
        WHERE status IN ('generating', 'done', 'failed', 'needs_login')
        ORDER BY updated_at ASC, rowid ASC
        """
    ).fetchall()
    out: dict[str, int] = {}
    for idx, r in enumerate(rows, start=1):
        uid = str(r["owner_user_id"] or "")
        if uid:
            mem_seq = _OWNER_LAST_SERVED_SEQ.get((db_k, uid), 0)
            out[uid] = max(idx, mem_seq * 10000)
    for (dk, uid), mem_seq in _OWNER_LAST_SERVED_SEQ.items():
        if dk == db_k and uid:
            out[uid] = max(out.get(uid, 0), mem_seq * 10000)
    return out


def _queue_state_file() -> Path:
    config.ensure_base_dirs()
    return config.IMAGE_STUDIO_DIR / "queue_state.json"


def get_image_studio_queue_state() -> dict[str, Any]:
    """读取产品生图全局队列熔断/暂停状态（当遇到 Google 登录过期或人机验证时自动熔断保护后续排队单）。"""
    p = _queue_state_file()
    if not p.is_file():
        return {"paused": False, "reason": "", "blocked_job_id": "", "paused_at": "", "auto_circuit_open": False}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "paused": bool(raw.get("paused", False)),
                "reason": str(raw.get("reason") or ""),
                "blocked_job_id": str(raw.get("blocked_job_id") or ""),
                "paused_at": str(raw.get("paused_at") or ""),
                "auto_circuit_open": bool(raw.get("auto_circuit_open", False)),
            }
    except Exception:
        pass
    return {"paused": False, "reason": "", "blocked_job_id": "", "paused_at": "", "auto_circuit_open": False}


def pause_image_studio_queue(
    reason: str = "",
    *,
    blocked_job_id: str = "",
    auto_circuit_open: bool = True,
) -> dict[str, Any]:
    """暂停产品生图队列，防止 Google Flow 未登录或触发验证码时后续排队任务连环撞墙报错。"""
    state = {
        "paused": True,
        "reason": (reason or "").strip() or "生图队列已暂停，请在 Ego Lite 检查 Google Flow 登录/验证状态后恢复。",
        "blocked_job_id": (blocked_job_id or "").strip(),
        "paused_at": utc_now_iso(),
        "auto_circuit_open": bool(auto_circuit_open),
    }
    p = _queue_state_file()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return state


def _clear_image_studio_queue_pause() -> dict[str, Any]:
    state = {"paused": False, "reason": "", "blocked_job_id": "", "paused_at": "", "auto_circuit_open": False}
    p = _queue_state_file()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return state


def _count_pending_items_in_list(items: list[Any]) -> int:
    cnt = 0
    for it in items or []:
        if not isinstance(it, dict) or it.get("is_sliced"):
            continue
        if it.get("status") != "done":
            cnt += 1
    return max(1, cnt) if items else 1


def compute_image_job_timeout_sec(pending_items_count: int) -> int:
    """按本单实际待生成图片张数动态计算超时上限（基础值不低于配置值，多图长条切分单按每张 135s 自动放宽，上限 3600s）。"""
    base_cfg = max(120, int(config.IMAGE_STUDIO_JOB_TIMEOUT_SEC))
    n = max(1, int(pending_items_count))
    adaptive = 180 + n * 135
    return min(3600, max(base_cfg, adaptive))


def _order_queued_image_rows(
    queued_rows: list[sqlite3.Row],
    *,
    owner_last_served: dict[str, int] | None = None,
    now_dt: datetime | None = None,
) -> list[tuple[sqlite3.Row, int]]:
    """对所有 queued 任务执行「防饥饿 + 小单/单张重抽优先 + 多员工最少近期服务公平轮转(LRS Round-Robin) + FIFO」确定性排序。"""
    if not queued_rows:
        return []
    ref_now = now_dt or datetime.now(timezone.utc)
    served_map = owner_last_served or {}
    distinct_owners = {str(r["owner_user_id"] or "") for r in queued_rows if str(r["owner_user_id"] or "")}
    enable_rr = len(distinct_owners) > 1

    # 先按同员工内部 FIFO 排好每位员工自己的第 1 单、第 2 单、第 3 单（round_idx = 0, 1, 2...），实现严格的「第1轮每人1单 -> 第2轮每人1单」
    raw_entries: list[dict[str, Any]] = []
    for r in queued_rows:
        try:
            items = json.loads(r["items_json"] or "[]")
        except Exception:
            items = []
        pending_n = _count_pending_items_in_list(items if isinstance(items, list) else [])
        queue_ts = str(r["updated_at"] or r["created_at"] or "")
        waited_sec = 0.0
        if queue_ts:
            try:
                dt = datetime.fromisoformat(queue_ts)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                waited_sec = max(0.0, (ref_now - dt).total_seconds())
            except ValueError:
                waited_sec = 0.0
        rowid_val = int(r["rowid"]) if "rowid" in r.keys() else 0
        raw_entries.append(
            {
                "row": r,
                "pending_n": pending_n,
                "queue_ts": queue_ts,
                "waited_sec": waited_sec,
                "rowid": rowid_val,
                "owner": str(r["owner_user_id"] or ""),
                "express_tier": 0 if pending_n <= EXPRESS_SMALL_JOB_MAX_ITEMS else 1,
            }
        )

    raw_entries.sort(key=lambda e: (e["express_tier"], e["queue_ts"], e["rowid"]))
    per_owner_turn: dict[tuple[int, str], int] = {}
    scored: list[tuple[tuple[int, int, int, int, str, int], sqlite3.Row, int]] = []
    for e in raw_entries:
        anti_starve = 0 if e["waited_sec"] >= ANTI_STARVATION_WAIT_SEC else 1
        exp = e["express_tier"]
        owner = e["owner"]
        if enable_rr and owner:
            t_key = (exp, owner)
            turn_idx = per_owner_turn.get(t_key, 0)
            per_owner_turn[t_key] = turn_idx + 1
            last_srv = served_map.get(owner, -1)
        else:
            turn_idx = 0
            last_srv = 0
        key = (anti_starve, exp, turn_idx, last_srv, e["queue_ts"], e["rowid"])
        scored.append((key, e["row"], e["pending_n"]))

    scored.sort(key=lambda x: x[0])
    return [(item[1], item[2]) for item in scored]


def claim_next_image_studio_job() -> dict[str, Any] | None:
    """原子认领下一条 queued 生图任务（支持熔断暂停保护、<=2张小单优先、多员工公平轮转与防饥饿）。"""
    init_image_studio_db()
    if get_image_studio_queue_state().get("paused"):
        return None
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        queued_rows = conn.execute(
            "SELECT rowid, * FROM image_studio_jobs WHERE status = 'queued'"
        ).fetchall()
        if not queued_rows:
            conn.commit()
            return None
        served_map = _build_owner_last_served_map(conn)
        ordered = _order_queued_image_rows(queued_rows, owner_last_served=served_map, now_dt=now_dt)
        chosen_row, _ = ordered[0]
        jid = str(chosen_row["job_id"])
        chosen_owner = str(chosen_row["owner_user_id"] or "")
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
        if chosen_owner:
            _OWNER_LAST_SERVED_SEQ[(str(config.IMAGE_STUDIO_DIR.resolve()), chosen_owner)] = _next_rr_seq()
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
    root = image_studio_job_dir(job_id).resolve()
    items = list(job.get("items") or [])
    for it in items:
        rel = str(it.get("output_rel") or "").strip()
        file_ok = False
        if rel:
            p = (root / rel).resolve()
            file_ok = root in p.parents and p.is_file() and p.stat().st_size >= 1024
        if it.get("status") != "done" or not file_ok:
            it["status"] = "pending"
            it["output_rel"] = ""
            it["completed_at"] = ""
            it["error"] = ""
    retried = update_image_studio_job(
        job_id,
        status="queued",
        progress_text="已重新加入 Ego Lite 生图队列（已完成图片将自动跳过）...",
        error_text="",
        items=items,
    )
    # 若管理员/员工在完成验证后直接点击了熔断单的重试，同步自动解除全局熔断锁
    q_state = get_image_studio_queue_state()
    if q_state.get("paused") and q_state.get("auto_circuit_open"):
        _clear_image_studio_queue_pause()
    return retried


def resume_image_studio_queue(*, requeue_needs_login: bool = True) -> dict[str, Any]:
    """解除生图队列熔断/暂停状态，并自动将所有处于 needs_login 的受阻工单放回 queued 断点续跑。"""
    init_image_studio_db()
    _clear_image_studio_queue_pause()
    requeued_ids: list[str] = []
    if requeue_needs_login:
        blocked_jobs = list_image_studio_jobs(status="needs_login", limit=100)
        for bj in reversed(blocked_jobs):
            try:
                retry_image_studio_job(bj["job_id"])
                requeued_ids.append(bj["job_id"])
            except Exception:
                pass
    image_studio_worker.trigger()
    st = get_image_studio_status()
    st["requeued_job_ids"] = requeued_ids
    return st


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
    target["completed_at"] = ""
    target["error"] = ""
    # 若重抽的是 3D 四视图母图，同步清理该母图之前切分出的旧单视角子图，待新图出完可重新切分
    cleaned_items: list[dict[str, Any]] = []
    root_resolved = image_studio_job_dir(job_id).resolve()
    for it in items:
        if it.get("parent_item_id") == item_id:
            s_rel = str(it.get("output_rel") or "").strip()
            if s_rel:
                sp = (root_resolved / s_rel).resolve()
                if root_resolved in sp.parents and sp.exists():
                    sp.unlink(missing_ok=True)
            continue
        cleaned_items.append(it)
    return update_image_studio_job(
        job_id,
        status="queued",
        progress_text=f"已排队重生成「{target.get('title') or item_id}」...",
        error_text="",
        items=cleaned_items,
    )


def split_multiview_image_item(job_id: str, item_id: str) -> dict[str, Any]:
    """将 2×2 的 3D 多角度四视图母图本地无损切分为 4 张独立正方形白底单视角高清图（幂等覆盖，0 额外等待）。"""
    job = get_image_studio_job(job_id)
    items = [dict(x) for x in (job.get("items") or []) if isinstance(x, dict)]
    parent_idx = next((i for i, it in enumerate(items) if it.get("item_id") == item_id), -1)
    if parent_idx < 0:
        raise FileNotFoundError(f"找不到四视图子项: {item_id}")
    parent = items[parent_idx]
    out_rel = str(parent.get("output_rel") or "").strip()
    if parent.get("status") != "done" or not out_rel:
        raise ValueError("该四视图尚未生成完成，暂不可切分。")

    root = image_studio_job_dir(job_id).resolve()
    src_path = (root / out_rel).resolve()
    if root not in src_path.parents or not src_path.is_file():
        raise FileNotFoundError("找不到四视图原图文件。")

    mv_style = str(parent.get("multiview_style") or job.get("multiview_style") or "ortho_4")
    if mv_style == "iso_4":
        view_defs = [
            ("v1", "正视图 0°"),
            ("v2", "45°立体斜视图"),
            ("v3", "侧视图 90°"),
            ("v4", "背视图 180°"),
        ]
    else:
        view_defs = [
            ("v1", "正视图 0°"),
            ("v2", "左侧视图 90°"),
            ("v3", "背视图 180°"),
            ("v4", "右侧视图 270°"),
        ]

    outputs_dir = root / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    prod_name = str(job.get("product_name") or "产品").strip()
    res_label = str(parent.get("resolution") or job.get("resolution") or "2K")

    sliced_cards: list[dict[str, Any]] = []
    with Image.open(src_path) as raw_im:
        rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
        w, h = rgb.size
        mid_x, mid_y = max(1, w // 2), max(1, h // 2)
        quads = [
            (0, 0, mid_x, mid_y),
            (mid_x, 0, w, mid_y),
            (0, mid_y, mid_x, h),
            (mid_x, mid_y, w, h),
        ]
        for (suffix, view_label), (x0, y0, x1, y1) in zip(view_defs, quads):
            qw, qh = max(1, x1 - x0), max(1, y1 - y0)
            inset_x = max(0, int(round(qw * 0.012)))
            inset_y = max(0, int(round(qh * 0.012)))
            crop = rgb.crop((x0 + inset_x, y0 + inset_y, max(x0 + inset_x + 1, x1 - inset_x), max(y0 + inset_y + 1, y1 - inset_y)))
            side = max(crop.width, crop.height)
            canvas = Image.new("RGB", (side, side), (255, 255, 255))
            canvas.paste(crop, ((side - crop.width) // 2, (side - crop.height) // 2))
            slice_id = f"{item_id}_{suffix}"
            slice_path = (outputs_dir / f"{slice_id}.jpg").resolve()
            canvas.save(slice_path, format="JPEG", quality=95, optimize=True)
            sliced_cards.append(
                {
                    "item_id": slice_id,
                    "parent_item_id": item_id,
                    "is_sliced": True,
                    "category": "multiview_slice",
                    "category_label": f"3D单视角 · {view_label}",
                    "title": f"{prod_name} · {view_label}",
                    "aspect_ratio": "1:1",
                    "resolution": res_label,
                    "thinking": "高",
                    "status": "done",
                    "output_rel": slice_path.relative_to(root).as_posix(),
                    "completed_at": str(int(time.time())),
                    "width": side,
                    "height": side,
                    "error": "",
                    "prompt": "",
                }
            )

    # 移除旧同源切分子项并紧跟在四视图母图后面插入最新 4 张单视角图
    without_old = [it for it in items if it.get("parent_item_id") != item_id]
    new_parent_idx = next((i for i, it in enumerate(without_old) if it.get("item_id") == item_id), len(without_old) - 1)
    final_items = without_old[: new_parent_idx + 1] + sliced_cards + without_old[new_parent_idx + 1 :]
    return update_image_studio_job(job_id, items=final_items)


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


def enrich_image_jobs_queue_eta(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按真实调度优先级为所有 running/queued 生图任务注入前方排队单数、前方待生张数、极速通道标记与预计完成分钟数。"""
    if not jobs:
        return jobs
    init_image_studio_db()
    q_state = get_image_studio_queue_state()
    is_paused = bool(q_state.get("paused"))
    now_dt = datetime.now(timezone.utc)

    with _connect() as conn:
        gen_rows = conn.execute(
            "SELECT rowid, * FROM image_studio_jobs WHERE status = 'generating' ORDER BY updated_at ASC"
        ).fetchall()
        queued_rows = conn.execute(
            "SELECT rowid, * FROM image_studio_jobs WHERE status = 'queued'"
        ).fetchall()
        served_map = _build_owner_last_served_map(conn)

    ordered_queued = _order_queued_image_rows(queued_rows, owner_last_served=served_map, now_dt=now_dt)

    meta_map: dict[str, dict[str, Any]] = {}
    cum_images = 0
    cum_sec = 0.0
    jobs_ahead = 0

    for gr in gen_rows:
        try:
            g_items = json.loads(gr["items_json"] or "[]")
        except Exception:
            g_items = []
        rem_n = _count_pending_items_in_list(g_items if isinstance(g_items, list) else [])
        own_sec = rem_n * AVG_SEC_PER_FLOW_IMAGE
        meta_map[str(gr["job_id"])] = {
            "queue_jobs_ahead": 0,
            "images_ahead": 0,
            "pending_items": rem_n,
            "eta_minutes": max(1, int(round(own_sec / 60.0))),
            "is_express": rem_n <= EXPRESS_SMALL_JOB_MAX_ITEMS,
            "queue_paused": is_paused,
        }
        cum_images += rem_n
        cum_sec += own_sec
        jobs_ahead += 1

    for qr, pending_n in ordered_queued:
        own_sec = FLOW_PROJECT_SETUP_SEC + pending_n * AVG_SEC_PER_FLOW_IMAGE
        total_wait_sec = cum_sec + own_sec
        meta_map[str(qr["job_id"])] = {
            "queue_jobs_ahead": jobs_ahead,
            "images_ahead": cum_images,
            "pending_items": pending_n,
            "eta_minutes": max(1, int(round(total_wait_sec / 60.0))),
            "is_express": pending_n <= EXPRESS_SMALL_JOB_MAX_ITEMS,
            "queue_paused": is_paused,
        }
        cum_images += pending_n
        cum_sec += own_sec
        jobs_ahead += 1

    for j in jobs:
        info = meta_map.get(str(j.get("job_id") or ""))
        if info:
            j.update(info)
        else:
            j["queue_jobs_ahead"] = 0
            j["images_ahead"] = 0
            j["pending_items"] = max(0, int(j.get("items_total", 0)) - int(j.get("items_done", 0)))
            j["eta_minutes"] = 0
            j["is_express"] = False
            j["queue_paused"] = is_paused
    return jobs


def get_image_studio_status() -> dict[str, Any]:
    ego_bin = resolve_ego_browser_bin()
    q_state = get_image_studio_queue_state()
    queued_jobs = list_image_studio_jobs(status="queued", limit=200)
    generating_jobs = list_image_studio_jobs(status="generating", limit=20)
    needs_login_jobs = list_image_studio_jobs(status="needs_login", limit=50)
    total_pending_imgs = 0
    for j in [*generating_jobs, *queued_jobs]:
        total_pending_imgs += _count_pending_items_in_list(j.get("items") or [])
    est_total_sec = total_pending_imgs * AVG_SEC_PER_FLOW_IMAGE + len(queued_jobs) * FLOW_PROJECT_SETUP_SEC
    eta_min = max(1, int(round(est_total_sec / 60.0))) if total_pending_imgs > 0 else 0
    return {
        "ready": bool(ego_bin),
        "ego_browser_bin": ego_bin,
        "engine": "Ego Lite × Google Flow (Nano Banana 3)",
        "queued_count": len(queued_jobs),
        "generating_count": len(generating_jobs),
        "needs_login_count": len(needs_login_jobs),
        "total_pending_images": total_pending_imgs,
        "queue_eta_minutes": eta_min,
        "queue_paused": bool(q_state.get("paused")),
        "pause_reason": str(q_state.get("reason") or ""),
        "blocked_job_id": str(q_state.get("blocked_job_id") or ""),
        "auto_circuit_open": bool(q_state.get("auto_circuit_open", False)),
        "categories": IMAGE_STUDIO_CATEGORY_META,
    }


def _path_to_file_uri(p: Path) -> str:
    posix = p.resolve().as_posix()
    # 百分号编码中文路径字符，保留驱动器冒号与斜杠，保证 ESM import('file:///...') 100% 合法
    encoded = quote(posix, safe="/:")
    return f"file:///{encoded.lstrip('/')}"


def repair_existing_image_studio_jobs() -> int:
    """启动时幂等校准历史生图记录：修正 JPEG-in-.png 扩展名错位、回填真实 2K 像素尺寸与单图 completed_at 缓存戳。"""
    init_image_studio_db()
    jobs = list_image_studio_jobs(limit=200)
    repaired = 0
    for job in jobs:
        if job.get("status") == "generating":
            continue
        jid = str(job["job_id"])
        root = image_studio_job_dir(jid).resolve()
        if not root.exists():
            continue
        out_dir = root / "outputs"
        items = list(job.get("items") or [])
        changed = False
        for it in items:
            iid = str(it.get("item_id") or "")
            rel = str(it.get("output_rel") or "").strip()
            candidate: Path | None = None
            if rel:
                p = (root / rel).resolve()
                if root in p.parents and p.is_file() and p.stat().st_size >= 1024:
                    candidate = p
            if candidate is None and it.get("status") == "done" and out_dir.exists() and iid:
                for ext in (".jpg", ".png", ".webp", ".jpeg"):
                    p = (out_dir / f"{iid}{ext}").resolve()
                    if p.is_file() and p.stat().st_size >= 1024:
                        candidate = p
                        break
            if it.get("status") == "done" and candidate is not None:
                try:
                    norm_p, real_w, real_h = _normalize_saved_image_extension(candidate)
                    new_rel = norm_p.relative_to(root).as_posix()
                    stamp = str(it.get("completed_at") or "") or str(int(norm_p.stat().st_mtime))
                    if (
                        it.get("output_rel") != new_rel
                        or it.get("width") != real_w
                        or it.get("height") != real_h
                        or it.get("completed_at") != stamp
                    ):
                        it["output_rel"] = new_rel
                        it["width"] = real_w
                        it["height"] = real_h
                        it["completed_at"] = stamp
                        changed = True
                except Exception:
                    pass
            elif it.get("status") != "done" and (it.get("output_rel") or it.get("completed_at")):
                it["output_rel"] = ""
                it["completed_at"] = ""
                changed = True
        if changed:
            update_image_studio_job(jid, items=items)
            repaired += 1
    return repaired


def _find_existing_item_output(outputs_dir: Path, item_id: str, output_rel: str, root: Path) -> Path | None:
    if output_rel:
        p = (root / output_rel).resolve()
        if root in p.parents and p.is_file() and p.stat().st_size >= 1024:
            return p
    for ext in (".jpg", ".png", ".webp", ".jpeg"):
        p = (outputs_dir / f"{item_id}{ext}").resolve()
        if p.is_file() and p.stat().st_size >= 1024:
            return p
    return None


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
    prev_items_json = json.dumps(job.get("items") or [], ensure_ascii=False, sort_keys=True)
    items = [dict(x) for x in (job.get("items") or []) if isinstance(x, dict)]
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
        if st == "done" and out_p:
            try:
                resolved_out = Path(out_p).resolve()
                if not resolved_out.is_file():
                    existing_alt = _find_existing_item_output(root / "outputs", iid, str(it.get("output_rel") or ""), root.resolve())
                    if existing_alt is not None:
                        resolved_out = existing_alt
                if resolved_out.is_file() and resolved_out.stat().st_size >= 1024:
                    try:
                        resolved_out, real_w, real_h = _normalize_saved_image_extension(resolved_out)
                        if real_w and real_h:
                            it["width"], it["height"] = real_w, real_h
                    except Exception:
                        pass
                    rel = resolved_out.relative_to(root.resolve()).as_posix()
                    it["output_rel"] = rel
                    if not it.get("completed_at"):
                        it["completed_at"] = str(int(resolved_out.stat().st_mtime))
                else:
                    # 文件不存在或为空，绝不允许虚假标记为 done 导致前端出现裂图
                    it["status"] = "pending"
                    it["output_rel"] = ""
                    it["completed_at"] = ""
            except ValueError:
                it["output_rel"] = ""
                it["completed_at"] = ""
        elif st != "done":
            it["output_rel"] = ""
            it["completed_at"] = ""
        if not it.get("width") and info.get("width"):
            it["width"] = int(info["width"])
        if not it.get("height") and info.get("height"):
            it["height"] = int(info["height"])
        it["error"] = str(info.get("error") or "")

    next_progress_text = str(raw.get("message") or job.get("progress_text") or "")
    proj_url = str(raw.get("project_url") or "").strip()
    next_items_json = json.dumps(items, ensure_ascii=False, sort_keys=True)

    # 仅当子项状态、进度文案或该任务专属 project_url 真实变化时才写库，彻底消灭每 2 秒无意义刷新 updated_at 引发的前端重下风暴
    has_diff = (
        next_items_json != prev_items_json
        or next_progress_text != str(job.get("progress_text") or "")
        or (bool(proj_url) and proj_url != str(job.get("flow_project_url") or ""))
    )
    if has_diff:
        upd_fields: dict[str, Any] = {
            "items": items,
            "progress_text": next_progress_text,
        }
        if proj_url:
            upd_fields["flow_project_url"] = proj_url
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
    flow_ref = root / "input" / _flow_ref_filename(job_id)
    if not flow_ref.exists():
        orig = root / str(job.get("source_image_rel") or "input/product.png")
        _prepare_flow_upload_jpeg(orig, flow_ref)

    all_flow_refs: list[str] = [flow_ref.as_posix()]
    for idx, ex_rel in enumerate(job.get("extra_image_rels") or [], start=1):
        ex_flow = root / "input" / _flow_ref_filename(job_id, extra_idx=idx)
        if not ex_flow.exists():
            ex_orig = root / str(ex_rel)
            if ex_orig.exists():
                _prepare_flow_upload_jpeg(ex_orig, ex_flow)
        if ex_flow.exists():
            all_flow_refs.append(ex_flow.as_posix())

    progress_path = root / "flow_progress.json"
    progress_path.unlink(missing_ok=True)
    outputs_dir = root / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    # 严格按单任务隔离 Google Flow 项目：仅复用本任务已绑定的 flow_project_url（或管理员显式指定的环境变量），绝不跨不同产品任务串用同一项目
    saved_proj = str(job.get("flow_project_url") or "").strip() or config.FLOW_IMAGE_PROJECT_URL
    spec_items: list[dict[str, Any]] = []
    for it in job.get("items") or []:
        iid = str(it.get("item_id") or "")
        existing_out = _find_existing_item_output(outputs_dir, iid, str(it.get("output_rel") or ""), root)
        out_abs = existing_out if existing_out is not None else (outputs_dir / f"{iid}.jpg").resolve()
        use_all = bool(it.get("use_all_refs") or it.get("category") == "multiview")
        item_refs: list[str] = []
        flow_ref_rel = str(it.get("flow_ref_rel") or "").strip()
        if flow_ref_rel:
            item_flow_p = (root / flow_ref_rel).resolve()
            if root in item_flow_p.parents:
                if not item_flow_p.exists() and it.get("source_rel"):
                    src_alt = (root / str(it.get("source_rel"))).resolve()
                    if root in src_alt.parents and src_alt.is_file():
                        _prepare_flow_upload_jpeg(src_alt, item_flow_p)
                if item_flow_p.is_file():
                    item_refs.append(item_flow_p.as_posix())
        spec_items.append(
            {
                "item_id": iid,
                "category": it.get("category", "main"),
                "title": it.get("title", iid),
                "aspect_ratio": it.get("aspect_ratio", "1:1"),
                "resolution": it.get("resolution", job.get("resolution", "2K")),
                "thinking": it.get("thinking", "中"),
                "prompt": it.get("prompt", ""),
                "use_all_refs": use_all,
                "reference_images": item_refs,
                "output_abs": out_abs.as_posix(),
                "output_rel": it.get("output_rel", ""),
                "skip_existing": (it.get("status") == "done" and existing_out is not None) or bool(it.get("is_sliced")),
            }
        )

    spec_path = root / "flow_run_spec.json"
    spec_payload = {
        "job_id": job_id,
        "project_url": saved_proj,
        "progress_path": progress_path.as_posix(),
        "output_dir": outputs_dir.as_posix(),
        "resolution": job.get("resolution", "2K"),
        "reference_images": all_flow_refs,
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

    pending_to_run = sum(1 for s in spec_items if not s.get("skip_existing"))
    timeout_sec = compute_image_job_timeout_sec(max(1, pending_to_run))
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
        # 自动触发队列熔断：立刻暂停后续排队任务认领，避免后面几十条排队任务在 1 分钟内连环撞墙报错
        pause_image_studio_queue(
            f"{msg}（已自动熔断暂停生图队列保护后续任务，完成登录/验证后点击「恢复生图队列」即可自动续跑）",
            blocked_job_id=job_id,
            auto_circuit_open=True,
        )
        return update_image_studio_job(
            job_id,
            status="needs_login",
            progress_text="等待在 Ego Lite 完成登录/验证（生图队列已自动熔断保护）",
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
        try:
            repair_existing_image_studio_jobs()
        except Exception:
            pass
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
        if self._lock_fh is not None and not self._stop_event.is_set():
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._loop,
                    name="image-studio-flow-worker",
                    daemon=True,
                )
                self._thread.start()
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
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
                        except FileNotFoundError:
                            pass
                        except Exception:
                            pass
                    continue
            except Exception:
                time.sleep(1.0)
            self._wake.wait(timeout=self.poll_interval_sec)
            self._wake.clear()


image_studio_worker = ImageStudioWorkerManager()
