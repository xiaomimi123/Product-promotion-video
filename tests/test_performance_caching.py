"""前后端极速响应与流媒体强缓存加速层回归测试（ETag/304、JSON GZip、WebP 缩略图、首帧 JPEG 海报与 Range 206）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from drama_studio import config
from drama_studio.remake_store import (
    create_product,
    create_remake_job,
    create_session,
    init_remake_db,
    register_user,
    remake_job_dir,
    update_remake_job,
)
from drama_studio.web.app import app


def _make_sample_video(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=360x640:rate=12:duration=1.0",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(path),
    ]
    subprocess.run(cmd, check=True)


def _make_large_product_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (1400, 1400), (242, 244, 248))
    draw = ImageDraw.Draw(im)
    for i in range(0, 1400, 14):
        draw.ellipse((180 + i // 6, 180 + i // 8, 1220 - i // 7, 1220 - i // 5), outline=((i * 37) % 255, 90, 210), width=3)
    im.save(path, format="PNG", compress_level=1)


def test_etag_304_gzip_thumbs_posters_and_immutable_range_cache(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(config, "PRODUCTS_DIR", tmp_path / "assets" / "products")
    monkeypatch.setattr(config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    init_remake_db()

    admin = register_user("perf_admin", "pass1234", "性能管理员", role="admin")
    member = register_user("perf_member", "pass1234", "普通同事", role="member")
    admin_token = create_session(admin["user_id"])
    member_token = create_session(member["user_id"])

    large_png = tmp_path / "raw_prod.png"
    _make_large_product_png(large_png)
    prod = create_product(large_png, name="高清测试产品", size_spec="直径5.5cm")

    sample_mp4 = tmp_path / "ref.mp4"
    _make_sample_video(sample_mp4)

    # 创建多条任务使 JSON 体积超过 1KB 以触发 GZip
    first_job = None
    for idx in range(6):
        j = create_remake_job(
            reference_video_src=sample_mp4,
            product_image_src=large_png,
            title=f"极速缓存测试任务_{idx}",
            owner_user_id=admin["user_id"],
        )
        if idx == 0:
            first_job = j

    assert first_job is not None
    jid = first_job["job_id"]
    jroot = remake_job_dir(jid)
    out_mp4 = jroot / "output" / "master_clean.mp4"
    _make_sample_video(out_mp4)
    update_remake_job(jid, status="done", output_clean_rel="output/master_clean.mp4", shots_total=3, shots_done=3)

    client = TestClient(app)
    client.cookies.set("remake_session", admin_token)

    # 1. /api/remake/jobs 支持 GZip 压缩 + ETag + 304 Not Modified 零字节短路，且状态更新后立即刷新 ETag
    r1 = client.get("/api/remake/jobs?limit=2000", headers={"Accept-Encoding": "gzip"})
    assert r1.status_code == 200
    etag1 = r1.headers.get("ETag", "")
    assert etag1.startswith('W/"jobs-')
    assert len(r1.json()) == 6

    r304 = client.get("/api/remake/jobs?limit=2000", headers={"If-None-Match": etag1})
    assert r304.status_code == 304
    assert r304.content == b""

    update_remake_job(jid, progress_text="状态更新触发新指纹")
    r2 = client.get("/api/remake/jobs?limit=2000", headers={"If-None-Match": etag1})
    assert r2.status_code == 200
    assert r2.headers.get("ETag") != etag1

    # 2. 产品库缩略图通道（?thumb=1&v=...）：生成 WebP 轻量缩略图 + immutable 1 年强缓存 + ETag 304
    r_raw_img = client.get(f"/api/remake/products/{prod['product_id']}/image")
    r_thumb = client.get(f"/api/remake/products/{prod['product_id']}/image?thumb=1&v=1")
    assert r_raw_img.status_code == 200 and r_thumb.status_code == 200
    assert "immutable" in r_thumb.headers.get("Cache-Control", "")
    assert r_thumb.headers.get("Content-Type", "").startswith("image/webp")
    assert len(r_thumb.content) < len(r_raw_img.content) // 5

    thumb_etag = r_thumb.headers.get("ETag", "")
    assert thumb_etag
    r_thumb_304 = client.get(
        f"/api/remake/products/{prod['product_id']}/image?thumb=1&v=1",
        headers={"If-None-Match": thumb_etag},
    )
    assert r_thumb_304.status_code == 304

    # 3. 成片首帧 JPEG 海报缓存（/api/remake/jobs/{id}/poster）与员工权限隔离
    r_poster = client.get(f"/api/remake/jobs/{jid}/poster?track=clean&v=1")
    assert r_poster.status_code == 200
    assert r_poster.headers.get("Content-Type", "").startswith("image/jpeg")
    assert "immutable" in r_poster.headers.get("Cache-Control", "")
    assert len(r_poster.content) > 200

    other_client = TestClient(app)
    other_client.cookies.set("remake_session", member_token)
    assert other_client.get(f"/api/remake/jobs/{jid}/poster?track=clean&v=1").status_code == 403

    # 4. 视频文件（/remake-files/...）带 ?v= 开启 immutable 本地磁盘强缓存，且完整保留 206 Range 流式分片播放
    r_range = client.get(
        f"/remake-files/{jid}/output/master_clean.mp4?v=1",
        headers={"Range": "bytes=0-63"},
    )
    assert r_range.status_code == 206
    assert len(r_range.content) == 64
    assert "immutable" in r_range.headers.get("Cache-Control", "")
    assert "content-encoding" not in {k.lower() for k in r_range.headers.keys()}

    # 5. 静态模块强缓存 vs version.json 实时协商
    r_static_js = client.get("/static/js/state.js?v=1.28.0")
    assert r_static_js.status_code == 200
    assert "immutable" in r_static_js.headers.get("Cache-Control", "")

    r_ver_json = client.get("/static/version.json")
    assert r_ver_json.status_code == 200
    assert r_ver_json.headers.get("Cache-Control") == "no-cache"
