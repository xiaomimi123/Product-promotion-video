"""领域回归测试集。"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from drama_studio.demo import _make_demo_clip
from drama_studio.h3_client import MiniMaxH3Client
from drama_studio.remake_store import (
    CharacterT2IPlan,
    RemakePlan,
    RemakeShotPlan,
    SubtitleOverlayPlan,
    delete_remake_job,
    get_remake_job,
    remake_job_dir,
    save_remake_plan,
)
from drama_studio.remake_worker import preprocess_remake_job, run_remake_render_job
from drama_studio.storage import probe_media
from drama_studio.web import app as web_app_module
from drama_studio.web.app import app
from tests.workbench_helpers import (
    _dominant_freq_hz,
    _make_product_sound_burst_video,
    _make_tone_clip,
    _make_two_scene_reference_video,
    _register_and_login,
)


def test_h3_rv2v_and_t2i_offline_mock():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        src_vid = tmp / "src.mp4"
        _make_demo_clip(src_vid, "#334155", 736, 1280, 2.0, 24)
        ref_img = tmp / "prod.png"
        Image.new("RGB", (256, 256), (30, 120, 240)).save(ref_img)

        fake_mp4_bytes = src_vid.read_bytes()
        fake_png_bytes = ref_img.read_bytes()
        poll_count = {"rv2v": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            assert request.headers.get("X-API-Key") == "test-key"

            if url.endswith("/generate/t2i"):
                body = json.loads(request.read().decode("utf-8"))
                assert body["width"] == 1024 and body["height"] == 1024
                assert body["steps"] == 9 and body["cfg"] == 1.0
                return httpx.Response(200, json={"job_id": "t2i_01", "status": "queued"})

            if url.endswith("/generate/rv2v"):
                body = json.loads(request.read().decode("utf-8"))
                assert body["width"] == 736 and body["height"] == 1280
                assert body["steps"] == 25
                assert "speed_lora" not in body
                assert "use_turbo" not in body
                assert "source_video" in body and len(body["reference_images"]) == 1
                return httpx.Response(200, json={"job_id": "rv2v_01", "status": "queued"})

            if "/jobs/t2i_01/video" in url:
                return httpx.Response(200, content=fake_png_bytes)
            if "/jobs/t2i_01" in url:
                return httpx.Response(200, json={"job_id": "t2i_01", "status": "done"})

            if "/jobs/rv2v_01/video" in url:
                return httpx.Response(200, content=fake_mp4_bytes)
            if "/jobs/rv2v_01" in url:
                poll_count["rv2v"] += 1
                # 模拟首轮偶发 502，验证容错退避重试不中断任务
                if poll_count["rv2v"] == 1:
                    return httpx.Response(502, text="bad gateway")
                return httpx.Response(200, json={"job_id": "rv2v_01", "status": "done"})

            return httpx.Response(404)

        mock_http = httpx.Client(transport=httpx.MockTransport(handler))
        h3 = MiniMaxH3Client(
            primary_url="http://192.0.2.10:8100/api/v1",
            fallback_url="",
            api_key="test-key",
            http_client=mock_http,
        )

        out_img = tmp / "out_char.png"
        res_t2i = h3.generate_t2i(prompt="studio corgi", output_path=out_img, wait_step_sec=1)
        assert res_t2i["job_id"] == "t2i_01"
        assert out_img.exists() and out_img.stat().st_size > 100

        out_vid = tmp / "out_shot.mp4"
        res_rv2v = h3.generate_rv2v(
            source_video=src_vid,
            reference_images=[ref_img],
            prompt="subject_definitions: test",
            output_path=out_vid,
            total_frames=56,
            wait_step_sec=1,
        )
        assert res_rv2v["job_id"] == "rv2v_01"
        assert res_rv2v["total_frames"] == 56
        assert poll_count["rv2v"] == 2
        assert out_vid.exists() and out_vid.stat().st_size > 1000


def test_remake_workbench_full_lifecycle(monkeypatch, tmp_path):
    from drama_studio import config as ds_config

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    job_id: str | None = None
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ref_mp4 = tmp / "ref_tiktok.mp4"
        _make_two_scene_reference_video(ref_mp4)
        prod_png = tmp / "prod_ball.png"
        Image.new("RGB", (256, 256), (40, 100, 230)).save(prod_png)
        fake_gen_mp4 = tmp / "gen_clip.mp4"
        _make_demo_clip(fake_gen_mp4, "#0f766e", 736, 1280, 1.8, 24)
        fake_gen_bytes = fake_gen_mp4.read_bytes()
        fake_char_bytes = prod_png.read_bytes()

        # 1. 验证首页与 /studio 路由及提交接口（测试内直接走同步预处理，避免后台线程竞争 mock）
        from drama_studio.remake_worker import worker_manager

        orig_start = worker_manager.start
        orig_trigger = worker_manager.trigger
        worker_manager.start = lambda: None  # type: ignore[method-assign]
        worker_manager.trigger = lambda: None  # type: ignore[method-assign]
        try:
            with TestClient(app) as client:
                r_home = client.get("/")
                assert r_home.status_code == 200
                assert "爆款视频复刻工作台" in r_home.text
                assert "切换到 AI 短剧带货工作台" not in r_home.text

                r_studio = client.get("/studio")
                assert r_studio.status_code == 200
                assert "AI 短剧带货工作台" in r_studio.text

                # 注册首位员工（自动成为管理员并写入 Session Cookie）
                _register_and_login(client, "xiaowang", "pass1234", "小王")

                r_info = client.get("/api/remake/info")
                assert r_info.status_code == 200
                assert "lan_url" in r_info.json()
                assert r_info.json()["authenticated"] is True

                # 提交任务（缺少产品图应返回 400）
                with ref_mp4.open("rb") as vf:
                    r_bad = client.post(
                        "/api/remake/jobs",
                        files={"reference_video": ("ref_tiktok.mp4", vf, "video/mp4")},
                        data={"submitter": "小王", "mode": "remix"},
                    )
                assert r_bad.status_code == 400

                # 正常提交任务
                with ref_mp4.open("rb") as vf, prod_png.open("rb") as pf:
                    r_sub = client.post(
                        "/api/remake/jobs",
                        files={
                            "reference_video": ("ref_tiktok.mp4", vf, "video/mp4"),
                            "product_image": ("prod_ball.png", pf, "image/png"),
                        },
                        data={
                            "submitter": "小王",
                            "mode": "remix",
                            "title": "飞碟球测试复刻",
                            "note": "换柯基与蓝色6灯飞碟球",
                        },
                    )
                assert r_sub.status_code == 200
                created = r_sub.json()
                job_id = created["job_id"]
                assert created["status"] == "queued_preprocess"
                assert created["submitter"] == "小王"

                # 2. 本机自动切镜与帧网格对齐 -> waiting_analysis
                pre = preprocess_remake_job(job_id)
                assert pre["status"] == "waiting_analysis"
                assert pre["shots_total"] >= 1
                root = remake_job_dir(job_id)
                assert (root / "analysis_brief.md").exists()
                assert (root / "plan_draft.json").exists()
                assert (root / "contact_sheet.jpg").exists()
                s01_meta = probe_media(root / "source_shots" / "S01.mp4")
                assert s01_meta["width"] == 736 and s01_meta["height"] == 1280

                # 3. 本机 AI 写好 plan.json 并提交入队
                draft = json.loads((root / "plan_draft.json").read_text(encoding="utf-8"))
                shots = [
                    RemakeShotPlan(
                        shot_id=s["shot_id"],
                        source_video=s["source_video"],
                        total_frames=s["total_frames"],
                        prompt="subject_definitions:\n<Subject 1>: blue ball\nnon_diegetic_music: N/A",
                        reference_images=s["reference_images"],
                        steps=25,
                    )
                    for s in draft["shots"]
                ]
                plan = RemakePlan(
                    job_id=job_id,
                    mode="remix",
                    character_t2i=CharacterT2IPlan(prompt="Studio portrait of a cute Corgi on light gray backdrop"),
                    shots=shots,
                    subtitle=SubtitleOverlayPlan(
                        enabled=True,
                        hook_text="Wait until it pops open!",
                        cta_text='Comment "BALL" for link',
                    ),
                )
                r_plan = client.post(f"/api/remake/jobs/{job_id}/plan", json=plan.model_dump())
                assert r_plan.status_code == 200
                assert r_plan.json()["status"] == "queued_render"

                # 4. 串行调用副机 t2i + rv2v 并完成 FFmpeg 光学精修双母版合成
                h3_calls = {"t2i": 0, "rv2v": 0}

                def handler(request: httpx.Request) -> httpx.Response:
                    url = str(request.url)
                    if url.endswith("/health"):
                        return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
                    if url.endswith("/generate/t2i"):
                        h3_calls["t2i"] += 1
                        return httpx.Response(200, json={"job_id": "j_t2i", "status": "queued"})
                    if url.endswith("/generate/rv2v"):
                        h3_calls["rv2v"] += 1
                        return httpx.Response(200, json={"job_id": f"j_rv_{h3_calls['rv2v']}", "status": "queued"})
                    if "/jobs/j_t2i/video" in url:
                        return httpx.Response(200, content=fake_char_bytes)
                    if "/jobs/j_t2i" in url:
                        return httpx.Response(200, json={"job_id": "j_t2i", "status": "done"})
                    if "/video" in url:
                        return httpx.Response(200, content=fake_gen_bytes)
                    if "/jobs/" in url:
                        return httpx.Response(200, json={"status": "done"})
                    return httpx.Response(404)

                mock_h3 = MiniMaxH3Client(
                    primary_url="http://192.0.2.10:8100/api/v1",
                    fallback_url="",
                    api_key="test-key",
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                )

                done_job = run_remake_render_job(job_id, h3_client=mock_h3)
                assert done_job["status"] == "done"
                assert h3_calls["t2i"] == 1
                assert h3_calls["rv2v"] == len(shots)
                assert done_job["output_clean_rel"] == "output/master_clean.mp4"
                assert done_job["output_subtitled_rel"] == "output/master_subtitled.mp4"

                clean_meta = probe_media(root / done_job["output_clean_rel"])
                sub_meta = probe_media(root / done_job["output_subtitled_rel"])
                assert clean_meta["width"] == 1080 and clean_meta["height"] == 1920
                assert abs(clean_meta["fps"] - 30.0) < 0.5 and clean_meta["has_audio"] is True
                assert sub_meta["width"] == 1080 and sub_meta["height"] == 1920 and sub_meta["has_audio"] is True

                # 5. 验证断点续跑：重跑时已生成的 t2i 和 rv2v 全部跳过，不再发 H3 请求
                prev_t2i, prev_rv2v = h3_calls["t2i"], h3_calls["rv2v"]
                save_remake_plan(job_id, plan, queue_render=True)
                run_remake_render_job(job_id, h3_client=mock_h3)
                assert h3_calls["t2i"] == prev_t2i
                assert h3_calls["rv2v"] == prev_rv2v

                # 6. 验证前端可正常下载纯净母版与贴字终稿
                r_dl_clean = client.get(
                    f"/remake-files/{job_id}/{done_job['output_clean_rel']}",
                    params={"download": "1", "name": "demo_clean.mp4"},
                )
                assert r_dl_clean.status_code == 200
                assert "attachment" in r_dl_clean.headers.get("content-disposition", "")
                assert len(r_dl_clean.content) > 5000

                r_dl_sub = client.get(
                    f"/remake-files/{job_id}/{done_job['output_subtitled_rel']}",
                    params={"download": "1", "name": "demo_sub.mp4"},
                )
                assert r_dl_sub.status_code == 200
                assert len(r_dl_sub.content) > 5000

                # 7. 验证列表查询与删除
                r_list = client.get("/api/remake/jobs", params={"submitter": "小王"})
                assert r_list.status_code == 200
                assert any(x["job_id"] == job_id for x in r_list.json())

                r_del = client.delete(f"/api/remake/jobs/{job_id}")
                assert r_del.status_code == 200
                job_id = None
        finally:
            worker_manager.start = orig_start  # type: ignore[method-assign]
            worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
            if job_id is not None:
                try:
                    get_remake_job(job_id)
                    delete_remake_job(job_id)
                except Exception:
                    pass


def test_product_library_crud_and_submit_by_product_id(monkeypatch, tmp_path):
    created_pid: str | None = None
    created_jid: str | None = None
    from drama_studio import config as ds_config
    from drama_studio.remake_store import delete_product
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        prod_img = tmp / "cup.png"
        Image.new("RGB", (128, 128), (120, 200, 140)).save(prod_img)
        ref_mp4 = tmp / "clip.mp4"
        _make_demo_clip(ref_mp4, "#334155", 480, 864, 1.5, 24)

        try:
            with TestClient(app) as client:
                _register_and_login(client, "ajie", "pass1234", "阿杰")
                # 1. 新增产品
                with prod_img.open("rb") as pf:
                    r_add = client.post(
                        "/api/remake/products",
                        files={"file": ("cup.png", pf, "image/png")},
                        data={"name": "测试保温杯", "category": "家居好物"},
                    )
                assert r_add.status_code == 200
                prod = r_add.json()
                created_pid = prod["product_id"]
                assert prod["name"] == "测试保温杯"
                assert prod["category"] == "家居好物"

                # 2. 获取图片 & 列表
                r_img = client.get(f"/api/remake/products/{created_pid}/image")
                assert r_img.status_code == 200
                assert len(r_img.content) > 50

                # 3. 改名
                r_upd = client.patch(
                    f"/api/remake/products/{created_pid}",
                    json={"name": "绿色保温杯", "category": "爆款水杯"},
                )
                assert r_upd.status_code == 200
                assert r_upd.json()["name"] == "绿色保温杯"

                # 4. 使用 product_id 提交复刻任务
                with ref_mp4.open("rb") as vf:
                    r_job = client.post(
                        "/api/remake/jobs",
                        files={"reference_video": ("clip.mp4", vf, "video/mp4")},
                        data={"product_id": created_pid, "submitter": "阿杰", "mode": "swap"},
                    )
                assert r_job.status_code == 200
                created_jid = r_job.json()["job_id"]

                # 5. 删除产品不影响已提交任务
                r_del_p = client.delete(f"/api/remake/products/{created_pid}")
                assert r_del_p.status_code == 200
                created_pid = None

                r_get_j = client.get(f"/api/remake/jobs/{created_jid}")
                assert r_get_j.status_code == 200
                assert (remake_job_dir(created_jid) / r_get_j.json()["product_image_rel"]).exists()

                client.delete(f"/api/remake/jobs/{created_jid}")
                created_jid = None
        finally:
            worker_manager.start = orig_start  # type: ignore[method-assign]
            worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
            if created_jid is not None:
                try:
                    delete_remake_job(created_jid)
                except Exception:
                    pass
            if created_pid is not None:
                try:
                    delete_product(created_pid)
                except Exception:
                    pass


def test_remake_preview_video_transcodes_to_browser_h264(monkeypatch, tmp_path):
    """验证 /api/remake/preview-video 可把非常规编码视频转成浏览器通用的 H.264 预览流。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    # 生成一个 MPEG-4 Part 2 / MOV 容器的视频，模拟 Windows 浏览器无法本地解码的上传文件
    src_mov = tmp_path / "iphone_clip.mov"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=#2563eb:s=720x1280:d=1.5:r=24",
            "-c:v",
            "mpeg4",
            "-q:v",
            "5",
            str(src_mov),
        ],
        check=True,
    )

    try:
        with TestClient(app) as client:
            _register_and_login(client, "win_tester", "pass1234", "Win测试员")
            with src_mov.open("rb") as vf:
                resp = client.post(
                    "/api/remake/preview-video",
                    files={"file": ("iphone_clip.mov", vf, "video/quicktime")},
                )
        assert resp.status_code == 200
        assert resp.headers.get("content-type", "").startswith("video/mp4")
        out_mp4 = tmp_path / "preview.mp4"
        out_mp4.write_bytes(resp.content)
        meta = probe_media(out_mp4)
        assert meta["width"] <= 540 and meta["width"] > 0 and meta["height"] > 0
        codec = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "default=nw=1:nk=1",
                str(out_mp4),
            ],
            text=True,
        ).strip()
        assert codec == "h264"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_employee_auth_and_strict_job_isolation(monkeypatch, tmp_path):
    """验证员工注册登录、首名管理员、按员工严格隔离任务/文件，以及公司统一共享产品库。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    prod_img = tmp_path / "shared_prod.png"
    Image.new("RGB", (128, 128), (50, 150, 220)).save(prod_img)
    ref_mp4 = tmp_path / "clip.mp4"
    _make_demo_clip(ref_mp4, "#334155", 480, 864, 1.2, 24)

    try:
        with TestClient(app) as c_anon, TestClient(app) as c_admin, TestClient(app) as c_emp1, TestClient(app) as c_emp2:
            # 1. 未登录不可访问任务与产品库，但 /api/auth/me 告知尚无账号
            r_me0 = c_anon.get("/api/auth/me")
            assert r_me0.status_code == 200
            assert r_me0.json()["authenticated"] is False
            assert r_me0.json()["has_users"] is False
            assert c_anon.get("/api/remake/jobs").status_code == 401
            assert c_anon.get("/api/remake/products").status_code == 401

            # 2. 首位注册者自动为管理员，后续自助注册为普通员工
            u_admin = _register_and_login(c_admin, "boss", "boss123", "主管")
            assert u_admin["role"] == "admin"

            u_emp1 = _register_and_login(c_emp1, "alice", "alice123", "爱丽丝")
            u_emp2 = _register_and_login(c_emp2, "bob", "bob123", "鲍勃")
            assert u_emp1["role"] == "member"
            assert u_emp2["role"] == "member"

            # 3. 公共产品库：员工 1 上传产品，员工 2 和管理员均可查看、选用和编辑
            with prod_img.open("rb") as pf:
                r_p = c_emp1.post(
                    "/api/remake/products",
                    files={"file": ("shared_prod.png", pf, "image/png")},
                    data={"name": "共享飞碟球", "category": "宠物"},
                )
            assert r_p.status_code == 200
            pid = r_p.json()["product_id"]

            assert any(p["product_id"] == pid for p in c_emp2.get("/api/remake/products").json())
            assert c_emp2.get(f"/api/remake/products/{pid}/image").status_code == 200
            assert c_emp2.patch(f"/api/remake/products/{pid}", json={"name": "全员共享飞碟球"}).status_code == 200

            # 4. 员工 1 与员工 2 分别提交复刻任务
            with ref_mp4.open("rb") as vf:
                r_j1 = c_emp1.post(
                    "/api/remake/jobs",
                    files={"reference_video": ("a.mp4", vf, "video/mp4")},
                    data={"product_id": pid, "mode": "swap", "title": "爱丽丝的项目"},
                )
            assert r_j1.status_code == 200
            j1 = r_j1.json()
            assert j1["owner_user_id"] == u_emp1["user_id"]
            assert j1["submitter"] == "爱丽丝"

            with ref_mp4.open("rb") as vf:
                r_j2 = c_emp2.post(
                    "/api/remake/jobs",
                    files={"reference_video": ("b.mp4", vf, "video/mp4")},
                    data={"product_id": pid, "mode": "remix", "title": "鲍勃的项目"},
                )
            assert r_j2.status_code == 200
            j2 = r_j2.json()
            assert j2["owner_user_id"] == u_emp2["user_id"]

            # 5. 严格隔离校验：普通员工只能看自己，且无法通过接口或文件直链访问他人任务
            emp1_jobs = c_emp1.get("/api/remake/jobs", params={"scope": "all", "owner_user_id": u_emp2["user_id"]}).json()
            assert [x["job_id"] for x in emp1_jobs] == [j1["job_id"]]
            assert c_emp1.get(f"/api/remake/jobs/{j2['job_id']}").status_code == 403
            assert c_emp1.delete(f"/api/remake/jobs/{j2['job_id']}").status_code == 403
            assert c_emp1.get(f"/remake-files/{j2['job_id']}/{j2['reference_video_rel']}").status_code == 403
            assert c_emp1.get(f"/remake-files/{j1['job_id']}/{j1['reference_video_rel']}").status_code == 200

            emp2_jobs = c_emp2.get("/api/remake/jobs").json()
            assert [x["job_id"] for x in emp2_jobs] == [j2["job_id"]]
            assert c_emp2.get(f"/api/remake/jobs/{j1['job_id']}").status_code == 403

            # 6. 管理员可查看全员任务与文件，也可筛选 scope=mine
            admin_all = c_admin.get("/api/remake/jobs").json()
            assert {x["job_id"] for x in admin_all} == {j1["job_id"], j2["job_id"]}
            assert c_admin.get("/api/remake/jobs", params={"scope": "mine"}).json() == []
            assert c_admin.get(f"/remake-files/{j1['job_id']}/{j1['reference_video_rel']}").status_code == 200

            # 7. 管理员员工管理与账号停用即时失效
            assert c_emp1.get("/api/auth/users").status_code == 403
            users_list = c_admin.get("/api/auth/users").json()
            assert len(users_list) == 3
            # 不可停用最后一个管理员
            assert c_admin.patch(f"/api/auth/users/{u_admin['user_id']}", json={"is_active": False}).status_code == 400
            # 停用员工 2 后，其现有会话立刻失效（401）且无法重新登录
            assert c_admin.patch(f"/api/auth/users/{u_emp2['user_id']}", json={"is_active": False}).status_code == 200
            assert c_emp2.get("/api/remake/jobs").status_code == 401
            assert c_emp2.post("/api/auth/login", json={"username": "bob", "password": "bob123"}).status_code == 401

            # 8. 员工修改自己密码与登出重登
            assert c_emp1.patch(
                "/api/auth/me",
                json={"display_name": "爱丽丝Pro", "old_password": "alice123", "new_password": "newpass99"},
            ).status_code == 200
            assert c_emp1.post("/api/auth/logout").status_code == 200
            assert c_emp1.get("/api/remake/jobs").status_code == 401
            assert c_emp1.post("/api/auth/login", json={"username": "alice", "password": "alice123"}).status_code == 401
            r_relogin = c_emp1.post("/api/auth/login", json={"username": "alice", "password": "newpass99"})
            assert r_relogin.status_code == 200
            assert r_relogin.json()["user"]["display_name"] == "爱丽丝Pro"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_dual_node_parallel_render_and_failover(monkeypatch, tmp_path):
    """验证双机 H3 节点池解析、并发探活、分镜级并发派发以及单节点异常自动转移。"""
    import threading
    import time

    from drama_studio import config as ds_config
    from drama_studio.h3_client import H3WorkerNode, probe_h3_cluster
    from drama_studio.remake_store import create_remake_job

    # 1. 解析多节点字符串
    parsed = ds_config.parse_h3_workers(
        "节点1(本机5080)|http://127.0.0.1:8100/api/v1|key1,节点2(5080)|http://192.168.0.40:8100/api/v1|key2"
    )
    assert len(parsed) == 2
    assert parsed[0]["name"] == "节点1(本机5080)" and parsed[0]["api_key"] == "key1"
    assert parsed[1]["base_url"] == "http://192.168.0.40:8100/api/v1" and parsed[1]["api_key"] == "key2"

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    ref_mp4 = tmp_path / "ref.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (60, 140, 220)).save(prod_png)
    fake_clip = tmp_path / "fake_gen.mp4"
    _make_demo_clip(fake_clip, "#1d4ed8", 736, 1280, 1.2, 24)
    fake_bytes = fake_clip.read_bytes()

    created = create_remake_job(
        reference_video_src=ref_mp4,
        product_image_src=prod_png,
        title="双机并发冒烟",
        submitter="测试员",
        mode="swap",
    )
    job_id = created["job_id"]
    root = remake_job_dir(job_id)

    # 准备 4 颗待渲染源分镜
    shots: list[RemakeShotPlan] = []
    for i in range(1, 5):
        sid = f"S{i:02d}"
        src = root / "source_shots" / f"{sid}.mp4"
        src.write_bytes(fake_bytes)
        shots.append(
            RemakeShotPlan(
                shot_id=sid,
                source_video=f"source_shots/{sid}.mp4",
                total_frames=56,
                prompt=f"subject_definitions:\n<Subject 1>: product shot {sid}\nnon_diegetic_music: N/A",
                reference_images=[created["product_image_rel"]],
            )
        )
    save_remake_plan(job_id, RemakePlan(job_id=job_id, mode="swap", shots=shots), queue_render=True)

    # 构造 2 个模拟节点：验证并发执行，并让 node_2 在第 2 次请求时报 500 触发自动容灾转移到 node_1
    lock = threading.Lock()
    active_count = 0
    max_concurrency = 0
    node_hits: dict[str, int] = {"node_1": 0, "node_2": 0}
    node2_rv2v_calls = 0

    def make_client(node_id: str, fail_on_second_rv2v: bool = False) -> MiniMaxH3Client:
        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal active_count, max_concurrency, node2_rv2v_calls
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v", "t2i"]})
            if url.endswith("/generate/rv2v"):
                with lock:
                    active_count += 1
                    max_concurrency = max(max_concurrency, active_count)
                    if node_id == "node_2":
                        node2_rv2v_calls += 1
                        should_fail = fail_on_second_rv2v and node2_rv2v_calls == 2
                    else:
                        should_fail = False
                try:
                    time.sleep(0.08)
                    if should_fail:
                        return httpx.Response(500, text="simulated node_2 GPU transient error")
                    with lock:
                        node_hits[node_id] += 1
                        seq = node_hits[node_id]
                    return httpx.Response(200, json={"job_id": f"{node_id}_rv_{seq}", "status": "queued"})
                finally:
                    with lock:
                        active_count -= 1
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return MiniMaxH3Client(
            primary_url=f"http://{node_id}.local:8100/api/v1",
            fallback_url="",
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    nodes = [
        H3WorkerNode("node_1", "节点1(本机5080)", make_client("node_1")),
        H3WorkerNode("node_2", "节点2(5080)", make_client("node_2", fail_on_second_rv2v=True)),
    ]

    cluster = probe_h3_cluster(nodes)
    assert cluster["online"] is True
    assert cluster["nodes_total"] == 2
    assert cluster["nodes_online"] == 2

    done_job = run_remake_render_job(job_id, h3_nodes=nodes)
    assert done_job["status"] == "done"
    assert done_job["shots_done"] == 4
    assert node_hits["node_1"] >= 1 and node_hits["node_2"] >= 1
    assert node_hits["node_1"] + node_hits["node_2"] == 4
    assert max_concurrency >= 2
    assert set(done_job["shot_states"].keys()) == {"S01", "S02", "S03", "S04"}
    assert all(v["status"] == "done" for v in done_job["shot_states"].values())


def test_lpt_dispatch_order_and_grid_frames_no_overshoot(monkeypatch, tmp_path):
    """验证零损加速优化：帧网格不无谓向上多凑冗余帧，且多机调度严格按 LPT 最长帧数优先派发。"""
    import threading

    from drama_studio import config as ds_config
    from drama_studio.h3_client import H3WorkerNode
    from drama_studio.remake_store import create_remake_job
    from drama_studio.remake_worker import _choose_h3_grid_frames

    # 1. 帧网格防过冲验证（杜绝 2.0s/3.5s 无谓向上多算 17 帧）
    assert _choose_h3_grid_frames(1.2) == 39
    assert _choose_h3_grid_frames(2.0) == 39
    assert _choose_h3_grid_frames(2.2) == 56
    assert _choose_h3_grid_frames(3.5) == 73
    assert _choose_h3_grid_frames(3.7) == 90
    assert _choose_h3_grid_frames(4.4) == 107

    # 2. LPT 最长帧数优先派发验证
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    ref_mp4 = tmp_path / "ref.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (90, 180, 120)).save(prod_png)
    fake_clip = tmp_path / "fake.mp4"
    _make_demo_clip(fake_clip, "#0f766e", 736, 1280, 1.0, 24)
    fake_bytes = fake_clip.read_bytes()

    created = create_remake_job(
        reference_video_src=ref_mp4,
        product_image_src=prod_png,
        title="LPT调度验证",
        submitter="测试员",
        mode="swap",
    )
    job_id = created["job_id"]
    root = remake_job_dir(job_id)

    frame_plan = [("S01", 39), ("S02", 39), ("S03", 107), ("S04", 90)]
    shots: list[RemakeShotPlan] = []
    for sid, frames in frame_plan:
        (root / "source_shots" / f"{sid}.mp4").write_bytes(fake_bytes)
        shots.append(
            RemakeShotPlan(
                shot_id=sid,
                source_video=f"source_shots/{sid}.mp4",
                total_frames=frames,
                prompt=f"subject_definitions:\n<Subject 1>: {sid}\nnon_diegetic_music: N/A",
                reference_images=[created["product_image_rel"]],
            )
        )
    save_remake_plan(job_id, RemakePlan(job_id=job_id, mode="swap", shots=shots), queue_render=True)

    lock = threading.Lock()
    dispatched_frames: list[int] = []

    def make_client(node_id: str) -> MiniMaxH3Client:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v"]})
            if url.endswith("/generate/rv2v"):
                body = json.loads(request.read().decode("utf-8"))
                with lock:
                    dispatched_frames.append(int(body["total_frames"]))
                    seq = len(dispatched_frames)
                return httpx.Response(200, json={"job_id": f"{node_id}_{seq}", "status": "queued"})
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return MiniMaxH3Client(
            primary_url=f"http://{node_id}.local:8100/api/v1",
            fallback_url="",
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    nodes = [
        H3WorkerNode("node_1", "节点1", make_client("node_1")),
        H3WorkerNode("node_2", "节点2", make_client("node_2")),
    ]
    done = run_remake_render_job(job_id, h3_nodes=nodes)
    assert done["status"] == "done"
    # 前两颗被双机领走的镜头必须是帧数最长的 107 与 90 帧（集合相等，不受线程启动先后影响）
    assert set(dispatched_frames[:2]) == {107, 90}
    assert dispatched_frames[2:] == [39, 39]


def test_worker_manager_single_instance_lock(monkeypatch, tmp_path):
    """验证单实例独占文件锁：同一工作区第二个 Worker 不会重复启动线程或覆盖进行中任务。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_worker import RemakeWorkerManager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    w1 = RemakeWorkerManager(poll_interval_sec=5.0)
    w2 = RemakeWorkerManager(poll_interval_sec=5.0)
    try:
        w1.start()
        assert w1._lock_fh is not None
        assert w1._prep_thread is not None and w1._prep_thread.is_alive()
        assert w1._render_thread is not None and w1._render_thread.is_alive()

        # 第二个实例应因锁被占用而静默跳过，绝不拉起重复调度线程
        w2.start()
        assert w2._lock_fh is None
        assert w2._prep_thread is None
        assert w2._render_thread is None
    finally:
        w2.stop()
        w1.stop()

    # 释放后新实例可正常抢锁启动
    w3 = RemakeWorkerManager(poll_interval_sec=5.0)
    try:
        w3.start()
        assert w3._lock_fh is not None
        assert w3._render_thread is not None and w3._render_thread.is_alive()
    finally:
        w3.stop()


def test_cross_job_tail_gap_prefetch_and_queue_eta(monkeypatch, tmp_path):
    """验证跨任务尾隙预取（Job A 尾镜占用节点1时，节点2立即预取 Job B 并行）以及全局排队位次/ETA 计算。"""
    import threading
    import time

    from drama_studio import config as ds_config
    from drama_studio.h3_client import H3WorkerNode
    from drama_studio.remake_store import (
        claim_next_job,
        create_remake_job,
        enrich_jobs_queue_eta,
        list_remake_jobs,
    )
    from drama_studio.remake_worker import run_remake_render_pipeline

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    ref_mp4 = tmp_path / "ref.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (50, 120, 210)).save(prod_png)
    fake_clip = tmp_path / "clip.mp4"
    _make_demo_clip(fake_clip, "#2563eb", 736, 1280, 1.0, 24)
    fake_bytes = fake_clip.read_bytes()

    # 创建 2 条单镜任务（模拟 Job A 进入尾镜只剩 1 镜，Job B 在 queued_render 等待预取）
    def make_one_shot_job(title: str, frames: int) -> str:
        created = create_remake_job(
            reference_video_src=ref_mp4,
            product_image_src=prod_png,
            title=title,
            submitter="测试员",
            mode="swap",
        )
        jid = created["job_id"]
        root = remake_job_dir(jid)
        (root / "source_shots" / "S01.mp4").write_bytes(fake_bytes)
        plan = RemakePlan(
            job_id=jid,
            mode="swap",
            shots=[
                RemakeShotPlan(
                    shot_id="S01",
                    source_video="source_shots/S01.mp4",
                    total_frames=frames,
                    prompt=f"subject_definitions:\n<Subject 1>: {title}\nnon_diegetic_music: N/A",
                    reference_images=[created["product_image_rel"]],
                )
            ],
        )
        save_remake_plan(jid, plan, queue_render=True)
        return jid

    jid_a = make_one_shot_job("JobA_tail", 90)
    jid_b = make_one_shot_job("JobB_prefetch", 56)

    # 1. 验证全局排队位次与 ETA 计算（2 张 GPU 槽位）
    enriched = enrich_jobs_queue_eta(list_remake_jobs(), gpu_count=2)
    by_id = {x["job_id"]: x for x in enriched}
    assert by_id[jid_a]["queue_jobs_ahead"] == 0
    assert by_id[jid_b]["queue_jobs_ahead"] == 1
    assert by_id[jid_b]["queue_total_active"] == 2
    assert by_id[jid_b]["eta_minutes"] >= by_id[jid_a]["eta_minutes"] >= 1

    # 2. 验证双卡跨任务并发：Job A 只有 1 镜，启动后另一张空闲卡必须立即预取 Job B 并行渲染
    lock = threading.Lock()
    active_jobs_in_gpu: set[str] = set()
    max_parallel_jobs = 0

    def make_client(node_id: str) -> MiniMaxH3Client:
        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal max_parallel_jobs
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v"]})
            if url.endswith("/generate/rv2v"):
                body = json.loads(request.read().decode("utf-8"))
                tag = "A" if "JobA_tail" in body["prompt"] else "B"
                with lock:
                    active_jobs_in_gpu.add(tag)
                    max_parallel_jobs = max(max_parallel_jobs, len(active_jobs_in_gpu))
                try:
                    time.sleep(0.18)
                finally:
                    with lock:
                        active_jobs_in_gpu.discard(tag)
                return httpx.Response(200, json={"job_id": f"{node_id}_{tag}", "status": "queued"})
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return MiniMaxH3Client(
            primary_url=f"http://{node_id}.local:8100/api/v1",
            fallback_url="",
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    nodes = [
        H3WorkerNode("node_1", "节点1", make_client("node_1")),
        H3WorkerNode("node_2", "节点2", make_client("node_2")),
    ]

    first = claim_next_job("queued_render", "generating", "启动首单")
    assert first is not None and first["job_id"] == jid_a

    results = run_remake_render_pipeline(
        jid_a,
        claim_next_fn=lambda: claim_next_job("queued_render", "generating", "尾隙预取下一单"),
        h3_nodes=nodes,
    )
    assert set(results.keys()) == {jid_a, jid_b}
    assert results[jid_a]["status"] == "done"
    assert results[jid_b]["status"] == "done"
    # 核心断言：两张卡确实同时在渲染 Job A 与 Job B（跨任务 0 空卡）
    assert max_parallel_jobs == 2


def test_p0_seed_products_never_self_duplicates(monkeypatch, tmp_path):
    """P0 防复发测试：多次初始化空白库时，PRODUCTS_DIR 内绝不自我复制膨胀。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_store import init_remake_db, list_products

    prod_dir = tmp_path / "products"
    prod_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), (10, 20, 30)).save(prod_dir / "prod_1234abcd.jpg")
    Image.new("RGB", (64, 64), (40, 50, 60)).save(prod_dir / "manual_ball.png")

    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", prod_dir)
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_empty")

    # 连续在 3 个独立新数据库上初始化
    for i in range(3):
        monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / f"db_{i}")
        init_remake_db()
        prods = list_products()
        assert len(prods) == 1
        assert prods[0]["filename"] == "manual_ball.png"

    # 目录内文件总数始终严格保持 2 个，绝无指数翻倍
    assert sorted(p.name for p in prod_dir.iterdir()) == ["manual_ball.png", "prod_1234abcd.jpg"]


def test_p1_offline_node_hot_rejoin_during_batch(monkeypatch, tmp_path):
    """P1 测试：批次启动时节点 2 离线，运行中途恢复在线后自动热加入并发池分担剩余分镜。"""
    import threading
    import time

    from drama_studio import config as ds_config
    from drama_studio.h3_client import H3WorkerNode
    from drama_studio.remake_store import create_remake_job
    from drama_studio.remake_worker import run_remake_render_pipeline

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    ref_mp4 = tmp_path / "ref.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (64, 64), (90, 120, 200)).save(prod_png)
    fake_clip = tmp_path / "clip.mp4"
    _make_demo_clip(fake_clip, "#1e40af", 736, 1280, 1.0, 24)
    fake_bytes = fake_clip.read_bytes()

    created = create_remake_job(ref_mp4, prod_png, title="热重连测试", submitter="测试员", mode="swap")
    jid = created["job_id"]
    root = remake_job_dir(jid)
    shots = []
    for i in range(1, 5):
        sid = f"S{i:02d}"
        (root / "source_shots" / f"{sid}.mp4").write_bytes(fake_bytes)
        shots.append(
            RemakeShotPlan(
                shot_id=sid,
                source_video=f"source_shots/{sid}.mp4",
                total_frames=56,
                prompt=f"subject_definitions:\n<Subject 1>: {sid}\nnon_diegetic_music: N/A",
                reference_images=[created["product_image_rel"]],
            )
        )
    save_remake_plan(jid, RemakePlan(job_id=jid, mode="swap", shots=shots), queue_render=True)

    node2_online = threading.Event()
    hits = {"node_1": 0, "node_2": 0}
    lock = threading.Lock()

    def make_client(node_id: str) -> MiniMaxH3Client:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if node_id == "node_2" and not node2_online.is_set():
                raise httpx.ConnectError("node 2 offline")
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v"]})
            if url.endswith("/generate/rv2v"):
                if node_id == "node_1":
                    # 节点 1 开始跑第 1 镜时模拟节点 2 重启恢复上线
                    node2_online.set()
                    time.sleep(0.18)
                else:
                    time.sleep(0.05)
                with lock:
                    hits[node_id] += 1
                    seq = hits[node_id]
                return httpx.Response(200, json={"job_id": f"{node_id}_{seq}", "status": "queued"})
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return MiniMaxH3Client(
            primary_url=f"http://{node_id}.local:8100/api/v1",
            fallback_url="",
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    nodes = [
        H3WorkerNode("node_1", "节点1", make_client("node_1")),
        H3WorkerNode("node_2", "节点2", make_client("node_2")),
    ]
    results = run_remake_render_pipeline(jid, h3_nodes=nodes, rejoin_probe_interval_sec=0.04)
    assert results[jid]["status"] == "done"
    assert hits["node_1"] >= 1 and hits["node_2"] >= 1
    assert hits["node_1"] + hits["node_2"] == 4


def test_p2_security_gates_redaction_and_login_rate_limit(monkeypatch, tmp_path):
    """P2 安全测试：/studio 与项目接口受登录保护、未登录路径与内网地址脱敏、登录防爆破限流。"""
    from drama_studio import config as ds_config
    from drama_studio.web import app as web_app

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    web_app._LOGIN_FAILURES.clear()

    from drama_studio.remake_worker import worker_manager

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    try:
        with TestClient(app) as c_admin, TestClient(app) as c_anon:
            # 注册首位管理员激活账号门禁
            r_reg = c_admin.post(
                "/api/auth/register",
                json={"username": "secadmin", "password": "strongpass123", "display_name": "安全管理员"},
            )
            assert r_reg.status_code == 200

            # 1. 未登录访问 /api/remake/info 不泄露本机 orca_bin 与 lan_url
            r_info = c_anon.get("/api/remake/info")
            assert r_info.status_code == 200
            info_json = r_info.json()
            assert "orca_bin" not in info_json["auto_agent"]
            assert info_json["lan_url"] == ""
            assert info_json["products"] == []

            # 2. 未登录访问 /studio 重定向到 /，访问 /api/projects / /api/meta 返回 401
            r_studio = c_anon.get("/studio", follow_redirects=False)
            assert r_studio.status_code == 302
            assert r_studio.headers["location"] == "/"
            assert c_anon.get("/api/projects").status_code == 401
            assert c_anon.get("/api/meta").status_code == 401

            # 已登录管理员可正常访问 /studio 与 /api/meta
            assert c_admin.get("/studio").status_code == 200
            assert c_admin.get("/api/meta").status_code == 200

            # 3. 登录防爆破限流：连续 8 次失败后第 9 次返回 429
            for _ in range(web_app.LOGIN_MAX_FAILURES):
                r_bad = c_anon.post("/api/auth/login", json={"username": "secadmin", "password": "wrong"})
                assert r_bad.status_code == 401
            r_limited = c_anon.post("/api/auth/login", json={"username": "secadmin", "password": "wrong"})
            assert r_limited.status_code == 429
    finally:
        web_app._LOGIN_FAILURES.clear()
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_source_audio_preservation_dedupe_and_agent_listening(monkeypatch, tmp_path):
    """验证音频保护全链路：预处理提取原片 WAV + 响度分析 + 智能体听音指令 + 逐镜原声/混合路由 + 无感知防判重微调。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_worker import (
        composite_remake_masters,
        recomposite_remake_job,
        worker_manager,
    )

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    ref_mp4 = tmp_path / "ref_audio_prod.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (240, 180, 40)).save(prod_png)

    try:
        # 1. 通过 Web API 提交 preserve_source + audio_dedupe=true 任务
        with TestClient(app) as client:
            _register_and_login(client, "audio_tester", "pass1234", "音频测试员")
            with ref_mp4.open("rb") as vf, prod_png.open("rb") as pf:
                r_sub = client.post(
                    "/api/remake/jobs",
                    files={
                        "reference_video": ("ref_audio_prod.mp4", vf, "video/mp4"),
                        "product_image": ("prod.png", pf, "image/png"),
                    },
                    data={
                        "mode": "remix",
                        "audio_mode": "preserve_source",
                        "audio_dedupe": "true",
                        "note": "保留发声玩具原声",
                    },
                )
            assert r_sub.status_code == 200, r_sub.text
            job = r_sub.json()
            assert job["audio_mode"] == "preserve_source"
            assert job["audio_dedupe"] is True

        job_id = job["job_id"]
        root = remake_job_dir(job_id)

        # 2. 预处理应自动导出 audio/reference_audio.wav，并在简报与智能体提示词中显式要求听音
        pre = preprocess_remake_job(job_id)
        assert pre["reference_audio_rel"] == "audio/reference_audio.wav"
        assert (root / "audio" / "reference_audio.wav").exists()
        brief_text = (root / "analysis_brief.md").read_text(encoding="utf-8")
        assert "reference_audio.wav" in brief_text
        assert "响度" in brief_text and "preserve_source" in brief_text

        draft = json.loads((root / "plan_draft.json").read_text(encoding="utf-8"))
        assert draft["audio_source"] == "source"
        assert draft["audio_dedupe"] is True
        assert draft["subtitle"]["bgm_volume"] == 0.0

        agent_prompt = build_remake_analysis_prompt(pre, root)
        assert "reference_audio.wav" in agent_prompt
        assert "preserve_source" in agent_prompt

        # 3. 构造两组不同频率的源镜（440Hz 产品专属音）与生成镜（1200Hz AI 音），校验混合路由与去重微调
        _make_tone_clip(root / "source_shots" / "S01.mp4", "#1d4ed8", 440, 1.6)
        _make_tone_clip(root / "source_shots" / "S02.mp4", "#b45309", 440, 1.6)
        _make_tone_clip(root / "generated_shots" / "S01.mp4", "#0f766e", 1200, 1.6)
        _make_tone_clip(root / "generated_shots" / "S02.mp4", "#7c2d12", 1200, 1.6)

        # 3a. 逐镜混合路由：S01 保留原声（440Hz + 去重微调约 443.5Hz），S02 用 AI 生成音（1200Hz）
        hybrid_plan = RemakePlan(
            job_id=job_id,
            mode="remix",
            audio_source="generated",
            audio_dedupe=True,
            shots=[
                RemakeShotPlan(
                    shot_id="S01",
                    source_video="source_shots/S01.mp4",
                    total_frames=39,
                    prompt="subject_definitions:\n<Subject 1>: toy\nnon_diegetic_music: N/A",
                    reference_images=[job["product_image_rel"]],
                    audio_source="source",
                ),
                RemakeShotPlan(
                    shot_id="S02",
                    source_video="source_shots/S02.mp4",
                    total_frames=39,
                    prompt="subject_definitions:\n<Subject 1>: toy\nnon_diegetic_music: N/A",
                    reference_images=[job["product_image_rel"]],
                    audio_source="generated",
                ),
            ],
            subtitle=SubtitleOverlayPlan(enabled=False, bgm_volume=0.0, native_audio_volume=1.0),
        )
        save_remake_plan(job_id, hybrid_plan, queue_render=False)
        recomp = recomposite_remake_job(job_id)
        assert recomp["status"] == "done"

        out_clean = root / recomp["output_clean_rel"]
        meta = probe_media(out_clean)
        assert meta["has_audio"] is True
        assert abs(meta["duration_sec"] - 3.2) < 0.25

        # S01 应保留原片 440Hz（+0.8% 防判重微调 -> ~443.5Hz），绝非 1200Hz
        f_s01 = _dominant_freq_hz(out_clean, 0.2, 1.2)
        assert 435.0 <= f_s01 <= 452.0, f"S01 应保留原声(440Hz+0.8%微调)，实测 {f_s01:.1f}Hz"
        # S02 应使用 AI 生成音 1200Hz
        f_s02 = _dominant_freq_hz(out_clean, 1.8, 1.2)
        assert 1180.0 <= f_s02 <= 1220.0, f"S02 应使用生成音(1200Hz)，实测 {f_s02:.1f}Hz"

        # 3b. 验证关闭 dedupe 时频率保持原始 440Hz，以及 mix 模式可成功合成不报错
        mix_plan = hybrid_plan.model_copy(
            update={
                "audio_dedupe": False,
                "shots": [
                    hybrid_plan.shots[0].model_copy(update={"audio_source": "source"}),
                    hybrid_plan.shots[1].model_copy(
                        update={
                            "audio_source": "mix",
                            "source_audio_volume": 0.9,
                            "generated_audio_volume": 0.7,
                        }
                    ),
                ],
            }
        )
        clean_rel2, _ = composite_remake_masters(job_id, mix_plan)
        f_s01_raw = _dominant_freq_hz(root / clean_rel2, 0.2, 1.2)
        assert 436.0 <= f_s01_raw <= 444.0, f"关闭 dedupe 时 S01 应为原频 440Hz，实测 {f_s01_raw:.1f}Hz"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_product_signature_sfx_library_and_beat_synced_overlay(monkeypatch, tmp_path):
    """验证产品库专属音效绑定/自动抽音/预览/删除、提单自动继承与按节拍融入 product_sfx 合成。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_worker import composite_remake_masters, worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    prod_png = tmp_path / "husky.png"
    Image.new("RGB", (128, 128), (240, 210, 40)).save(prod_png)
    ref_mp4 = tmp_path / "ref_noisy_cn.mp4"
    _make_two_scene_reference_video(ref_mp4)
    # 用带 660Hz 纯音的视频模拟“直接上传一段纯产品发声短视频自动抽音绑定”
    sfx_src_mp4 = tmp_path / "husky_sfx_clip.mp4"
    _make_tone_clip(sfx_src_mp4, "#facc15", 660, 2.2)

    try:
        with TestClient(app) as client:
            _register_and_login(client, "sfx_tester", "pass1234", "音效测试员")

            # 1. 创建产品并绑定专属音效（从 MP4 自动抽音为 44.1kHz stereo WAV）
            with prod_png.open("rb") as pf:
                r_prod = client.post(
                    "/api/remake/products",
                    files={"file": ("husky.png", pf, "image/png")},
                    data={"name": "拳击哈士奇手偶", "category": "发声玩具"},
                )
            assert r_prod.status_code == 200, r_prod.text
            pid = r_prod.json()["product_id"]
            assert r_prod.json()["has_sfx"] is False

            with sfx_src_mp4.open("rb") as sf:
                r_sfx = client.post(
                    f"/api/remake/products/{pid}/sfx",
                    files={"file": ("husky_sfx_clip.mp4", sf, "video/mp4")},
                    data={"label": "李小龙拳击干声"},
                )
            assert r_sfx.status_code == 200, r_sfx.text
            prod_with_sfx = r_sfx.json()
            assert prod_with_sfx["has_sfx"] is True
            assert prod_with_sfx["sfx_label"] == "李小龙拳击干声"
            assert prod_with_sfx["sfx_duration_sec"] >= 2.0

            # 2. 在线试听接口返回有效 WAV
            r_get_sfx = client.get(f"/api/remake/products/{pid}/sfx")
            assert r_get_sfx.status_code == 200
            assert r_get_sfx.headers.get("content-type", "").startswith("audio/wav")
            assert len(r_get_sfx.content) > 10000

            # 3. 选中该产品提单（audio_mode=product_sfx）应自动继承 assets/product_sfx.wav
            with ref_mp4.open("rb") as vf:
                r_job = client.post(
                    "/api/remake/jobs",
                    files={"reference_video": ("ref_noisy_cn.mp4", vf, "video/mp4")},
                    data={
                        "product_id": pid,
                        "mode": "remix",
                        "audio_mode": "product_sfx",
                        "audio_dedupe": "true",
                        "note": "去中文对话，融入产品专属音效",
                    },
                )
            assert r_job.status_code == 200, r_job.text
            job = r_job.json()
            assert job["audio_mode"] == "product_sfx"
            assert job["product_sfx_rel"] == "assets/product_sfx.wav"

            job_id = job["job_id"]
            root = remake_job_dir(job_id)
            assert (root / "assets" / "product_sfx.wav").exists()

            # 4. 预处理与派单指令应自动带上 product_sfx_path
            pre = preprocess_remake_job(job_id)
            draft = json.loads((root / "plan_draft.json").read_text(encoding="utf-8"))
            assert draft["audio_source"] == "product_sfx"
            assert draft["product_sfx_path"] == "assets/product_sfx.wav"
            assert draft["subtitle"]["bgm_volume"] == 0.0
            prompt = build_remake_analysis_prompt(pre, root)
            assert "product_sfx.wav" in prompt

            # 5. 频谱验证：原镜 440Hz、生成镜 1200Hz、产品干声 660Hz -> 合成后 S01 主频应为产品干声 ~665Hz（含 +0.8% 去重微调）
            _make_tone_clip(root / "source_shots" / "S01.mp4", "#1d4ed8", 440, 1.6)
            _make_tone_clip(root / "source_shots" / "S02.mp4", "#b45309", 440, 1.6)
            _make_tone_clip(root / "generated_shots" / "S01.mp4", "#0f766e", 1200, 1.6)
            _make_tone_clip(root / "generated_shots" / "S02.mp4", "#7c2d12", 1200, 1.6)

            plan = RemakePlan(
                job_id=job_id,
                mode="remix",
                audio_source="product_sfx",
                audio_dedupe=True,
                product_sfx_path="assets/product_sfx.wav",
                shots=[
                    RemakeShotPlan(
                        shot_id="S01",
                        source_video="source_shots/S01.mp4",
                        total_frames=39,
                        prompt="subject_definitions:\n<Subject 1>: husky\nnon_diegetic_music: N/A",
                        reference_images=[job["product_image_rel"]],
                        audio_source="product_sfx",
                        generated_audio_volume=0.2,
                        product_sfx_volume=1.0,
                    ),
                    RemakeShotPlan(
                        shot_id="S02",
                        source_video="source_shots/S02.mp4",
                        total_frames=39,
                        prompt="subject_definitions:\n<Subject 1>: husky\nnon_diegetic_music: N/A",
                        reference_images=[job["product_image_rel"]],
                        audio_source="generated",
                    ),
                ],
                subtitle=SubtitleOverlayPlan(enabled=False, bgm_volume=0.0, native_audio_volume=1.0),
            )
            clean_rel, _ = composite_remake_masters(job_id, plan)
            out_clean = root / clean_rel
            f_s01 = _dominant_freq_hz(out_clean, 0.2, 1.2)
            assert 655.0 <= f_s01 <= 675.0, f"S01 应融入 660Hz 产品干声(+0.8%微调)，实测 {f_s01:.1f}Hz"
            f_s02 = _dominant_freq_hz(out_clean, 1.8, 1.2)
            assert 1180.0 <= f_s02 <= 1220.0, f"S02 应走 AI 生成音(1200Hz)，实测 {f_s02:.1f}Hz"

            # 6. 验证清除产品专属音效接口
            r_clr = client.delete(f"/api/remake/products/{pid}/sfx")
            assert r_clr.status_code == 200
            assert r_clr.json()["has_sfx"] is False
            assert client.get(f"/api/remake/products/{pid}/sfx").status_code == 404
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_remake_intake_pause_and_resume(monkeypatch, tmp_path):
    """验证管理员暂停/恢复前端接单开关：暂停时拒绝新单(503)，不影响查看任务和产品库；普通员工无权改开关(403)。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    prod_img = tmp_path / "p.png"
    Image.new("RGB", (64, 64), (30, 120, 200)).save(prod_img)
    ref_mp4 = tmp_path / "v.mp4"
    _make_demo_clip(ref_mp4, "#1e3a8a", 480, 864, 1.0, 24)

    try:
        with TestClient(app) as c_admin, TestClient(app) as c_emp:
            _register_and_login(c_admin, "boss_intake", "pass1234", "管理员")
            _register_and_login(c_emp, "emp_intake", "pass1234", "员工")

            # 普通员工不能切换接单开关
            r_forbid = c_emp.post("/api/remake/intake", json={"paused": True, "reason": "越权"})
            assert r_forbid.status_code == 403

            # 管理员暂停接单
            r_pause = c_admin.post("/api/remake/intake", json={"paused": True, "reason": "系统维护中，暂停接单"})
            assert r_pause.status_code == 200
            assert r_pause.json()["paused"] is True
            assert c_emp.get("/api/remake/intake").json()["paused"] is True

            # 暂停后提交新任务被拒绝(503)，但查看任务与产品库仍正常(200)
            with ref_mp4.open("rb") as vf, prod_img.open("rb") as pf:
                r_blocked = c_emp.post(
                    "/api/remake/jobs",
                    files={
                        "reference_video": ("v.mp4", vf, "video/mp4"),
                        "product_image": ("p.png", pf, "image/png"),
                    },
                    data={"mode": "swap"},
                )
            assert r_blocked.status_code == 503
            assert "系统维护中" in r_blocked.json()["detail"]
            assert c_emp.get("/api/remake/jobs").status_code == 200
            assert c_emp.get("/api/remake/products").status_code == 200

            # 管理员恢复接单后，提交恢复正常
            r_resume = c_admin.post("/api/remake/intake", json={"paused": False})
            assert r_resume.status_code == 200
            assert r_resume.json()["paused"] is False
            with ref_mp4.open("rb") as vf, prod_img.open("rb") as pf:
                r_ok = c_emp.post(
                    "/api/remake/jobs",
                    files={
                        "reference_video": ("v.mp4", vf, "video/mp4"),
                        "product_image": ("p.png", pf, "image/png"),
                    },
                    data={"mode": "swap"},
                )
            assert r_ok.status_code == 200
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_dual_gpu_prefetch_race_and_mid_pipeline_rejoin(monkeypatch, tmp_path):
    """防复发回归测试：
    1) 任务切换间隙两张卡并发抢锁预取下一单时，绝不因 claim_lock 忙误判队列为空而自杀掉卡；
    2) 运行中途某张卡连续失败被临时隔离后，一旦恢复在线必须自动热重连回到双卡并发。
    """
    import threading
    import time

    from drama_studio import config as ds_config
    from drama_studio.h3_client import H3WorkerNode
    from drama_studio.remake_store import claim_next_job, create_remake_job
    from drama_studio.remake_worker import run_remake_render_pipeline

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    ref_mp4 = tmp_path / "ref.mp4"
    _make_demo_clip(ref_mp4, "#1e3a8a", 736, 1280, 1.5, 24)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (40, 120, 220)).save(prod_png)
    fake_clip = tmp_path / "fake.mp4"
    _make_demo_clip(fake_clip, "#0f766e", 736, 1280, 1.2, 24)
    fake_bytes = fake_clip.read_bytes()

    def make_multi_shot_job(tag: str, n_shots: int) -> str:
        created = create_remake_job(ref_mp4, prod_png, title=tag, submitter="测试", mode="swap")
        jid = created["job_id"]
        root = remake_job_dir(jid)
        shots = []
        for i in range(1, n_shots + 1):
            sid = f"S{i:02d}"
            sh = root / "source_shots" / f"{sid}.mp4"
            sh.write_bytes(fake_bytes)
            shots.append(
                RemakeShotPlan(
                    shot_id=sid,
                    source_video=f"source_shots/{sid}.mp4",
                    total_frames=56,
                    prompt=f"{tag}_{sid}",
                    reference_images=[created["product_image_rel"]],
                )
            )
        save_remake_plan(
            jid,
            RemakePlan(
                job_id=jid,
                mode="swap",
                shots=shots,
                subtitle=SubtitleOverlayPlan(enabled=False, bgm_volume=0.0),
            ),
            queue_render=True,
        )
        return jid

    # 场景 1：验证任务切换预取竞态绝不掉卡（Job1 2镜 -> 慢预取 0.25s -> Job2 4镜，两张卡都必须参与 Job2）
    jid1 = make_multi_shot_job("RaceJob1", 2)
    jid2 = make_multi_shot_job("RaceJob2", 4)
    job2_nodes: set[str] = set()
    lock = threading.Lock()

    def make_fast_node(node_id: str, name: str) -> H3WorkerNode:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v"]})
            if url.endswith("/generate/rv2v"):
                body = json.loads(request.read().decode("utf-8"))
                if body["prompt"].startswith("RaceJob2_"):
                    with lock:
                        job2_nodes.add(node_id)
                time.sleep(0.08)
                return httpx.Response(200, json={"job_id": f"{node_id}_{body['prompt']}", "status": "queued"})
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return H3WorkerNode(
            node_id=node_id,
            name=name,
            client=MiniMaxH3Client(
                primary_url=f"http://{node_id}.local:8100/api/v1",
                fallback_url="",
                api_key="test-key",
                http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            ),
        )

    def slow_claim_next():
        time.sleep(0.25)
        return claim_next_job("queued_render", "generating", "慢预取下一单")

    first = claim_next_job("queued_render", "generating", "首单")
    assert first is not None and first["job_id"] == jid1
    res1 = run_remake_render_pipeline(
        jid1,
        claim_next_fn=slow_claim_next,
        h3_nodes=[make_fast_node("node_1", "节点1"), make_fast_node("node_2", "节点2")],
        rejoin_probe_interval_sec=0.1,
    )
    assert res1[jid1]["status"] == "done"
    assert res1[jid2]["status"] == "done"
    assert job2_nodes == {"node_1", "node_2"}, f"任务切换预取竞态导致掉卡，Job2 仅用到: {job2_nodes}"

    # 场景 2：验证 node_1 中途连续失败 2 次被隔离后，恢复在线可自动热重连继续分担剩余分镜
    jid3 = make_multi_shot_job("RejoinJob3", 6)
    node1_state = {"fail_left": 2, "recovered_hits": 0}

    def make_flaky_node1() -> H3WorkerNode:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v"]})
            if url.endswith("/generate/rv2v"):
                with lock:
                    if node1_state["fail_left"] > 0:
                        node1_state["fail_left"] -= 1
                        return httpx.Response(500, text="simulated transient OOM")
                    node1_state["recovered_hits"] += 1
                time.sleep(0.08)
                return httpx.Response(200, json={"job_id": "n1_ok", "status": "queued"})
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return H3WorkerNode(
            node_id="node_1",
            name="节点1",
            client=MiniMaxH3Client(
                primary_url="http://node_1.local:8100/api/v1",
                fallback_url="",
                api_key="test-key",
                http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            ),
        )

    def make_slow_node2() -> H3WorkerNode:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            if url.endswith("/capabilities"):
                return httpx.Response(200, json={"modes": ["rv2v"]})
            if url.endswith("/generate/rv2v"):
                time.sleep(0.18)
                return httpx.Response(200, json={"job_id": "n2_ok", "status": "queued"})
            if "/video" in url:
                return httpx.Response(200, content=fake_bytes)
            if "/jobs/" in url:
                return httpx.Response(200, json={"status": "done"})
            return httpx.Response(404)

        return H3WorkerNode(
            node_id="node_2",
            name="节点2",
            client=MiniMaxH3Client(
                primary_url="http://node_2.local:8100/api/v1",
                fallback_url="",
                api_key="test-key",
                http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            ),
        )

    third = claim_next_job("queued_render", "generating", "重连验证单")
    assert third is not None and third["job_id"] == jid3
    res3 = run_remake_render_pipeline(
        jid3,
        claim_next_fn=None,
        h3_nodes=[make_flaky_node1(), make_slow_node2()],
        rejoin_probe_interval_sec=0.1,
    )
    assert res3[jid3]["status"] == "done"
    assert node1_state["recovered_hits"] >= 1, "中途被隔离的 node_1 恢复在线后未能自动热重连参与渲染"


def test_remake_video_duration_limit(monkeypatch, tmp_path):
    """验证上传参考视频 30 秒上限拦截：超长视频在创建任务与兼容预览接口均返回 400，30 秒内正常放行。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_MAX_VIDEO_DURATION_SEC", 30.0)

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    short_mp4 = tmp_path / "short_4s.mp4"
    _make_demo_clip(short_mp4, "#1e3a8a", 360, 640, 4.0, 12)
    long_mp4 = tmp_path / "long_34s.mp4"
    _make_demo_clip(long_mp4, "#b45309", 360, 640, 34.0, 12)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (40, 120, 220)).save(prod_png)

    try:
        with TestClient(app) as client:
            _register_and_login(client, "dur_tester", "pass1234", "时长测试员")

            r_info = client.get("/api/remake/info")
            assert r_info.status_code == 200
            assert r_info.json()["max_video_duration_sec"] == 30

            # 1. 34 秒视频在 /api/remake/jobs 应被 400 拦截
            with long_mp4.open("rb") as vf, prod_png.open("rb") as pf:
                r_long = client.post(
                    "/api/remake/jobs",
                    files={
                        "reference_video": ("long_34s.mp4", vf, "video/mp4"),
                        "product_image": ("prod.png", pf, "image/png"),
                    },
                    data={"mode": "swap"},
                )
            assert r_long.status_code == 400
            assert "30 秒" in r_long.json()["detail"]

            # 2. 34 秒视频在 /api/remake/preview-video 也应被 400 拦截
            with long_mp4.open("rb") as vf:
                r_prev = client.post(
                    "/api/remake/preview-video",
                    files={"file": ("long_34s.mp4", vf, "video/mp4")},
                )
            assert r_prev.status_code == 400
            assert "30 秒" in r_prev.json()["detail"]

            # 3. 4 秒视频正常放行
            with short_mp4.open("rb") as vf, prod_png.open("rb") as pf:
                r_ok = client.post(
                    "/api/remake/jobs",
                    files={
                        "reference_video": ("short_4s.mp4", vf, "video/mp4"),
                        "product_image": ("prod.png", pf, "image/png"),
                    },
                    data={"mode": "swap"},
                )
            assert r_ok.status_code == 200, r_ok.text
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_product_size_spec_and_rgba_normalization(monkeypatch, tmp_path):
    """验证产品库尺寸锚点全链路透传（产品库 -> 建单 -> brief -> Prompt）及 RGBA 透明底自动标准化为浅灰 RGB 居中图。"""
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    ref_mp4 = tmp_path / "ref_size.mp4"
    _make_two_scene_reference_video(ref_mp4)
    # 构造一张带透明底的 RGBA 产品图
    rgba_png = tmp_path / "saucer_rgba.png"
    im = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    for x in range(80, 320):
        for y in range(80, 320):
            im.putpixel((x, y), (220, 40, 40, 255))
    im.save(rgba_png)

    size_text = "直径约 15cm（拍扁约 22cm），成年人单手可握"
    try:
        with TestClient(app) as client:
            _register_and_login(client, "size_admin", "pass1234", "尺寸管理员")

            # 1. 添加产品到产品库并写入 size_spec
            with rgba_png.open("rb") as pf:
                r_add = client.post(
                    "/api/remake/products",
                    files={"file": ("saucer_rgba.png", pf, "image/png")},
                    data={"name": "红色单品飞碟球", "category": "宠物玩具", "size_spec": size_text},
                )
            assert r_add.status_code == 200, r_add.text
            prod = r_add.json()
            assert prod["size_spec"] == size_text
            pid = prod["product_id"]

            # 2. 更新产品尺寸
            new_size = "直径约 16cm（拍扁约 23cm），成年人单手刚好按住"
            r_patch = client.patch(
                f"/api/remake/products/{pid}",
                json={"size_spec": new_size},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["size_spec"] == new_size

            # 3. 选该产品建单 -> 自动继承 size_spec，且 assets/product_clean.png 转为 1024x1024 RGB 浅灰底居中图
            with ref_mp4.open("rb") as vf:
                r_job = client.post(
                    "/api/remake/jobs",
                    files={"reference_video": ("ref_size.mp4", vf, "video/mp4")},
                    data={"product_id": pid, "mode": "remix"},
                )
            assert r_job.status_code == 200, r_job.text
            job = r_job.json()
            assert job["product_size_spec"] == new_size

            jid = job["job_id"]
            pre = preprocess_remake_job(jid)
            root = remake_job_dir(jid)

            clean_img_path = root / "assets" / "product_clean.png"
            assert clean_img_path.exists()
            with Image.open(clean_img_path) as clean_im:
                assert clean_im.mode == "RGB"
                assert clean_im.size == (1024, 1024)
                # 边角像素应为统一浅灰棚拍底 (244, 244, 244)，中心为红色产品
                assert clean_im.getpixel((10, 10)) == (244, 244, 244)
                assert clean_im.getpixel((512, 512))[0] > 180

            brief = (root / "analysis_brief.md").read_text(encoding="utf-8")
            assert new_size in brief

            prompt = build_remake_analysis_prompt(pre, root)
            assert new_size in prompt
            assert "strictly match the exact physical scale" in prompt
            assert "替换宠物/主角体型必须与原片同量级" in prompt
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_small_product_white_bg_margin_normalization(tmp_path: Path, monkeypatch) -> None:
    """验证不透明白底紧贴构图产品图按真实尺寸自动补留白（小件 5.5cm 压到 ~50%），且实景非纯底图不被误裁。"""
    import numpy as np
    from PIL import Image, ImageDraw
    from drama_studio import config as ds_config
    from drama_studio.remake_store import create_remake_job, normalize_product_reference_image

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    # 1. 构造白底紧贴构图蓝球图（主体占 ~86%）
    tight_white = tmp_path / "tight_ball.png"
    im = Image.new("RGB", (600, 600), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.ellipse((42, 42, 558, 558), fill=(35, 95, 210))
    im.save(tight_white)

    out_small = tmp_path / "out_small.png"
    normalize_product_reference_image(tight_white, out_small, size_spec="直径5.5cm")
    arr_small = np.asarray(Image.open(out_small).convert("RGB"))
    assert arr_small.shape[:2] == (1024, 1024)
    ys, xs = np.where(np.max(np.abs(arr_small.astype(int) - 255), axis=2) > 18)
    occ_small = max((xs.max() - xs.min() + 1) / 1024.0, (ys.max() - ys.min() + 1) / 1024.0)
    assert 0.46 <= occ_small <= 0.54, f"5.5cm 小件占比应约 0.50，实测 {occ_small:.3f}"

    # 2. 同一张图若是 22cm 大件 -> 保持标准 0.72 占比
    out_large = tmp_path / "out_large.png"
    normalize_product_reference_image(tight_white, out_large, size_spec="直径22cm")
    arr_large = np.asarray(Image.open(out_large).convert("RGB"))
    ys2, xs2 = np.where(np.max(np.abs(arr_large.astype(int) - 255), axis=2) > 18)
    occ_large = max((xs2.max() - xs2.min() + 1) / 1024.0, (ys2.max() - ys2.min() + 1) / 1024.0)
    assert 0.68 <= occ_large <= 0.76, f"22cm 大件占比应约 0.72，实测 {occ_large:.3f}"

    # 3. 实景彩色非纯底图 -> 原样保留不被误裁
    real_scene = tmp_path / "real_scene.jpg"
    scene_im = Image.new("RGB", (640, 480), (95, 110, 80))
    ImageDraw.Draw(scene_im).rectangle((120, 80, 520, 400), fill=(210, 80, 60))
    scene_im.save(real_scene, format="JPEG")
    out_scene = tmp_path / "out_scene.jpg"
    normalize_product_reference_image(real_scene, out_scene, size_spec="直径5.5cm")
    assert Image.open(out_scene).size == (640, 480)

    # 4. 通过 create_remake_job 传入 product_size_spec 自动生成留白版 assets/product_clean.png
    ref_mp4 = tmp_path / "ref_size.mp4"
    _make_two_scene_reference_video(ref_mp4)
    job = create_remake_job(
        ref_mp4,
        tight_white,
        title="小球留白单",
        submitter="测试",
        mode="remix",
        product_size_spec="直径5.5cm",
    )
    clean_p = remake_job_dir(job["job_id"]) / "assets" / "product_clean.png"
    assert clean_p.exists()
    arr_job = np.asarray(Image.open(clean_p).convert("RGB"))
    ys3, xs3 = np.where(np.max(np.abs(arr_job.astype(int) - 255), axis=2) > 18)
    occ_job = max((xs3.max() - xs3.min() + 1) / 1024.0, (ys3.max() - ys3.min() + 1) / 1024.0)
    assert 0.46 <= occ_job <= 0.54


def test_empty_shot_v2v_routing_and_plan_validation(tmp_path: Path, monkeypatch) -> None:
    """验证空镜/产品出画镜允许 reference_images=[]（拦截残留 <Picture N>）并自动路由到 H3 原生 v2v。"""
    from PIL import Image
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_store import create_remake_job

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    ref_mp4 = tmp_path / "ref_empty.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_empty.png"
    Image.new("RGB", (128, 128), (220, 60, 60)).save(prod_png)

    job = create_remake_job(
        ref_mp4,
        prod_png,
        title="空镜路由单",
        submitter="测试",
        mode="remix",
        product_size_spec="直径5.5cm",
    )
    job_id = job["job_id"]
    pre = preprocess_remake_job(job_id)
    root = remake_job_dir(job_id)

    # 1. 验证接单指令已包含景别细节分级、小件紧凑类比、空镜 v2v 与防卡通眼残留护栏
    prompt_text = build_remake_analysis_prompt(pre, root)
    assert "景别细节分级" in prompt_text
    assert "ping-pong-ball sized" in prompt_text
    assert "reference_images: []" in prompt_text
    assert "zero cartoon eyes" in prompt_text
    assert "100% 统一应用新背景" in prompt_text

    draft = json.loads((root / "plan_draft.json").read_text(encoding="utf-8"))
    shot0 = draft["shots"][0]

    # 2. 空镜 reference_images=[] 若提示词误残留 <Picture 1> 必须拦截
    bad_empty = RemakePlan(
        job_id=job_id,
        mode="remix",
        shots=[
            RemakeShotPlan(
                shot_id=shot0["shot_id"],
                source_video=shot0["source_video"],
                total_frames=shot0["total_frames"],
                prompt="subject_definitions: <Subject 1> from <Picture 1> floating.",
                reference_images=[],
            )
        ],
    )
    try:
        save_remake_plan(job_id, bad_empty, queue_render=False)
        assert False, "空镜残留 <Picture 1> 应被拦截"
    except ValueError as exc:
        assert "<Picture" in str(exc)

    # 3. 干净的空镜 reference_images=[] 允许通过校验
    good_empty = RemakePlan(
        job_id=job_id,
        mode="remix",
        shots=[
            RemakeShotPlan(
                shot_id=shot0["shot_id"],
                source_video=shot0["source_video"],
                total_frames=shot0["total_frames"],
                prompt="subject_definitions: N/A (empty oak wood floor with no toy or product visible in frame).",
                reference_images=[],
            )
        ],
    )
    save_remake_plan(job_id, good_empty, queue_render=True)
    assert get_remake_job(job_id)["status"] == "queued_render"

    # 4. MiniMaxH3Client.generate_rv2v 收到 reference_images=[] 自动路由到 /generate/v2v 且不发 reference_images
    seen_paths: list[str] = []
    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/health"):
            return httpx.Response(200, json={"status": "ok"})
        if path.endswith("/generate/v2v"):
            seen_paths.append(path)
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            return httpx.Response(200, json={"job_id": "v2v_job_01", "status": "queued"})
        if path.endswith("/jobs/v2v_job_01"):
            return httpx.Response(200, json={"job_id": "v2v_job_01", "status": "done"})
        if path.endswith("/jobs/v2v_job_01/video"):
            return httpx.Response(200, content=b"FAKE_V2V_MP4")
        raise AssertionError(f"Unexpected path: {path}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_http:
        h3 = MiniMaxH3Client(
            primary_url="http://mock-h3:8100/api/v1",
            fallback_url="",
            api_key="test-key",
            http_client=mock_http,
        )
        out_mp4 = tmp_path / "empty_shot_out.mp4"
        res = h3.generate_rv2v(
            source_video=root / shot0["source_video"],
            reference_images=[],
            prompt="Empty matte oak floor with soft natural daylight, zero toys.",
            output_path=out_mp4,
            total_frames=22,
            wait_step_sec=1,
        )
        assert res["mode"] == "v2v"
        assert out_mp4.read_bytes() == b"FAKE_V2V_MP4"
        assert len(seen_paths) == 1 and seen_paths[0].endswith("/generate/v2v")
        assert "reference_images" not in seen_payloads[0]
        assert "ref_max_size" not in seen_payloads[0]
        assert "source_video" in seen_payloads[0]


def test_product_mold_fidelity_guard_blocks_silhouette_and_feature_drop(tmp_path: Path, monkeypatch) -> None:
    """回归验证工单 fb_20261224_173338_ac182a：
    1. 接单指令与拉片简报要求跨镜 <Subject 1> 逐字保留模具凹槽/纹理/灯环特征，严禁写成纯色轮廓剪影；
    2. save_remake_plan() 拦截 purely/strictly/as a ... sphere silhouette 或 featureless 等抹除模具特征写法；
    3. save_remake_plan() 拦截跨镜阉割 <Subject 1> 模具/发光结构特征（S01 有 grooves/LED 而 S02 删空）；
    4. 自然远距模具质感、双形态花瓣轮廓、纯宠物反应镜与空镜 v2v 均正常放行零误伤。
    """
    from PIL import Image
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_store import create_remake_job

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    ref_mp4 = tmp_path / "ref_mold.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_blue_ball.png"
    Image.new("RGB", (256, 256), (35, 95, 215)).save(prod_png)

    job = create_remake_job(
        ref_mp4,
        prod_png,
        title="宠物弹力球（蓝色）",
        submitter="陈润娜",
        mode="remix",
        product_size_spec="直径5.5cm",
        note="要加英文字幕，背景音除了音乐外，人声要英文的 场景可以换成在室外",
    )
    job_id = job["job_id"]
    pre = preprocess_remake_job(job_id)
    root = remake_job_dir(job_id)

    # 1. 验证接单 Prompt 与 analysis_brief.md 已包含跨镜模具恒定与禁纯色剪影铁律
    prompt_text = build_remake_analysis_prompt(pre, root)
    assert "跨镜 `<Subject 1>` 模具与尺寸 100% 恒定" in prompt_text
    assert "sphere silhouette" in prompt_text
    assert "purely as a ... silhouette" in prompt_text
    assert "clearly visible" in prompt_text

    brief_text = (root / "analysis_brief.md").read_text(encoding="utf-8")
    assert "小件防放大与模具保真平衡" in brief_text
    assert "sphere silhouette" in brief_text

    draft = json.loads((root / "plan_draft.json").read_text(encoding="utf-8"))
    assert len(draft["shots"]) >= 2
    s0, s1 = draft["shots"][0], draft["shots"][1]
    char_plan = CharacterT2IPlan(prompt="Clean studio photo of an Australian Shepherd dog on #E6E6E6 gray background")

    full_subj1 = (
        "<Subject 1> (from <Picture 1>): A royal-blue interactive pet jumping ball, a compact 5.5 cm diameter sphere, "
        "roughly ping-pong-ball sized, smaller than the dog's front paw, fitting easily inside a closed human fist, "
        "featuring molded geometric hexagonal and triangular surface grooves and a glowing cyan circular power-button LED ring."
    )
    stripped_subj1 = (
        "<Subject 1> (from <Picture 1>): A royal-blue interactive pet jumping ball, a compact 5.5 cm diameter sphere, "
        "roughly ping-pong-ball sized, smaller than the dog's front paw, fitting easily inside a closed human fist."
    )

    # 2. 复现故障写法 A：detailed_description 写了 "purely as a compact matte royal-blue 5.5 cm sphere silhouette" -> 必须拦截
    bad_silhouette_plan = RemakePlan(
        job_id=job_id,
        mode="remix",
        character_t2i=char_plan,
        shots=[
            RemakeShotPlan(
                shot_id=s0["shot_id"],
                source_video=s0["source_video"],
                total_frames=s0["total_frames"],
                prompt=f"subject_definitions:\n{full_subj1}\ndetailed_description:\nClose-up handheld shot of <Subject 1>.",
                reference_images=s0["reference_images"],
            ),
            RemakeShotPlan(
                shot_id=s1["shot_id"],
                source_video=s1["source_video"],
                total_frames=s1["total_frames"],
                prompt=(
                    f"subject_definitions:\n{full_subj1}\n"
                    "detailed_description:\nThe ball reads purely as a compact matte royal-blue 5.5 cm sphere silhouette on the pavers."
                ),
                reference_images=s1["reference_images"],
            ),
        ],
    )
    with pytest.raises(ValueError) as sil_exc:
        save_remake_plan(job_id, bad_silhouette_plan, queue_render=False)
    assert s1["shot_id"] in str(sil_exc.value)
    assert "纯轮廓/无纹理剪影" in str(sil_exc.value)

    # 3. 复现故障写法 B：未写 silhouette，但 S02 把 <Subject 1> 的几何凹槽与发光 LED 环特征全删了 -> 必须拦截
    bad_drop_plan = RemakePlan(
        job_id=job_id,
        mode="remix",
        character_t2i=char_plan,
        shots=[
            RemakeShotPlan(
                shot_id=s0["shot_id"],
                source_video=s0["source_video"],
                total_frames=s0["total_frames"],
                prompt=f"subject_definitions:\n{full_subj1}\ndetailed_description:\nClose-up handheld shot of <Subject 1>.",
                reference_images=s0["reference_images"],
            ),
            RemakeShotPlan(
                shot_id=s1["shot_id"],
                source_video=s1["source_video"],
                total_frames=s1["total_frames"],
                prompt=(
                    f"subject_definitions:\n{stripped_subj1}\n"
                    "detailed_description:\nMedium patio shot where <Subject 1> rolls across the flat stone tiles near the dog."
                ),
                reference_images=s1["reference_images"],
            ),
        ],
    )
    with pytest.raises(ValueError) as drop_exc:
        save_remake_plan(job_id, bad_drop_plan, queue_render=False)
    assert s1["shot_id"] in str(drop_exc.value)
    assert "删减了产品模具/结构特征" in str(drop_exc.value)
    assert "grooves" in str(drop_exc.value)

    # 4. 合法正例与边界条件：全镜保留完整 <Subject 1> + 远距自然模具质感 + 双形态 flower-disc silhouette + 纯角色反应镜放行
    good_plan = RemakePlan(
        job_id=job_id,
        mode="remix",
        character_t2i=char_plan,
        shots=[
            RemakeShotPlan(
                shot_id=s0["shot_id"],
                source_video=s0["source_video"],
                total_frames=s0["total_frames"],
                prompt=(
                    f"subject_definitions:\n{full_subj1}\n"
                    "detailed_description:\nClose-up patio shot holding <Subject 1> showing its molded geometric grooves and cyan LED ring."
                ),
                reference_images=s0["reference_images"],
            ),
            RemakeShotPlan(
                shot_id=s1["shot_id"],
                source_video=s1["source_video"],
                total_frames=s1["total_frames"],
                prompt=(
                    f"subject_definitions:\n{full_subj1}\n"
                    "retention_analysis:\nRetaining the overall flower-disc silhouette and molded geometric grooves.\n"
                    "detailed_description:\nMedium-wide patio shot where <Subject 1> rolls across the pavers, retaining its signature "
                    "molded geometric surface pattern and subtle cyan LED ring accent naturally at patio distance without artificial zoom."
                ),
                reference_images=s1["reference_images"],
            ),
            RemakeShotPlan(
                shot_id="S02_pet_only",
                source_video=s1["source_video"],
                total_frames=s1["total_frames"],
                prompt=(
                    "subject_definitions:\n<Subject 1> (from <Picture 1>): Friendly adult red-and-white Australian Shepherd dog.\n"
                    "detailed_description:\nEmpty floor with no toy visible while <Subject 1> trots across the patio."
                ),
                reference_images=["assets/character_clean.png"],
            ),
        ],
    )
    saved_job = save_remake_plan(job_id, good_plan, queue_render=True)
    assert saved_job["status"] == "queued_render"


def test_deleted_job_race_during_dispatch_and_intermediate_cleanup(monkeypatch, tmp_path):
    """验证删单竞态不会撞死派单逻辑，以及历史已完成任务中间切片无损归档清理（保留双母版与待修工单）。"""
    from datetime import datetime, timedelta, timezone

    from drama_studio import config as ds_config
    from drama_studio import remake_agent, remake_worker
    from drama_studio.remake_store import (
        _connect,
        cleanup_expired_sessions,
        cleanup_old_remake_intermediates,
        create_remake_feedback,
        create_remake_job,
        delete_remake_job,
        remake_job_dir,
        save_feedback_diagnosis,
        update_remake_job,
    )

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AUTO_AGENT_ENABLED", True)
    monkeypatch.setattr(remake_agent, "get_auto_agent_status", lambda: {"active": True, "dispatch_mode": "worker"})

    ref_mp4 = tmp_path / "ref_race.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_race.png"
    Image.new("RGB", (128, 128), (80, 150, 220)).save(prod_png)

    # 1. 模拟派单中途员工并发删除该任务：dispatch_next_waiting_analysis_job 必须静默返回 None，绝不二次抛 FileNotFoundError
    race_job = create_remake_job(ref_mp4, prod_png, title="竞态删单", submitter="小王", mode="swap")
    race_jid = race_job["job_id"]
    update_remake_job(race_jid, status="waiting_analysis")

    def delete_mid_dispatch(job_id: str):
        delete_remake_job(job_id)
        raise FileNotFoundError(f"模拟目录已被删除: {job_id}")

    monkeypatch.setattr(remake_worker, "dispatch_remake_agent_analysis", delete_mid_dispatch)
    assert remake_worker.dispatch_next_waiting_analysis_job() is None

    # 2. 验证历史中间切片无损归档清理：>7天且无未修工单的任务释放 source_shots/generated_shots/frames，保留成片与 contact_sheet.jpg
    old_done = create_remake_job(ref_mp4, prod_png, title="十天前已完成单", submitter="小王", mode="swap")["job_id"]
    protected_done = create_remake_job(ref_mp4, prod_png, title="有待修反馈单", submitter="小王", mode="swap")["job_id"]
    recent_done = create_remake_job(ref_mp4, prod_png, title="刚完成单", submitter="小王", mode="swap")["job_id"]

    old_iso = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")
    for jid, backdate in ((old_done, True), (protected_done, True), (recent_done, False)):
        rdir = remake_job_dir(jid)
        (rdir / "output" / "master_clean.mp4").write_bytes(b"final_video_clean" * 200)
        (rdir / "contact_sheet.jpg").write_bytes(b"contact_sheet_jpg" * 100)
        (rdir / "source_shots" / "S01.mp4").write_bytes(b"intermediate_src" * 500)
        (rdir / "generated_shots" / "S01.mp4").write_bytes(b"intermediate_gen" * 500)
        (rdir / "frames" / "S01_mid.jpg").write_bytes(b"frame_mid" * 200)
        update_remake_job(jid, status="done", output_clean_rel="output/master_clean.mp4")
        if backdate:
            with _connect() as conn:
                conn.execute("UPDATE remake_jobs SET updated_at = ?, created_at = ? WHERE job_id = ?", (old_iso, old_iso, jid))
                conn.commit()

    # 给 protected_done 挂一条待系统修复工单 -> 归档清理应自动保护跳过它
    fb = create_remake_feedback(
        protected_done,
        owner_user_id="u1",
        submitter="小王",
        issue_tags=["产品变形 / 货不对板"],
        user_description="需要留底排查",
    )
    save_feedback_diagnosis(
        fb["feedback_id"],
        category="agent_plan_bug",
        is_user_prompt_issue=False,
        summary="待修复",
        evidence="S01",
        advice="待修",
        needs_code_fix=True,
    )

    dry = cleanup_old_remake_intermediates(retention_days=7, dry_run=True)
    assert dry["jobs_cleaned"] == 1
    assert (remake_job_dir(old_done) / "source_shots" / "S01.mp4").exists()

    real = cleanup_old_remake_intermediates(retention_days=7, dry_run=False)
    assert real["jobs_cleaned"] == 1 and real["files_removed"] == 3 and real["bytes_freed"] > 0
    assert not (remake_job_dir(old_done) / "source_shots" / "S01.mp4").exists()
    assert not (remake_job_dir(old_done) / "generated_shots" / "S01.mp4").exists()
    assert not (remake_job_dir(old_done) / "frames" / "S01_mid.jpg").exists()
    # 最终双母版、原片与 contact_sheet 100% 完好保留
    assert (remake_job_dir(old_done) / "output" / "master_clean.mp4").is_file()
    assert (remake_job_dir(old_done) / "contact_sheet.jpg").is_file()
    # 受保护单与近期单的中间文件完全不动
    assert (remake_job_dir(protected_done) / "generated_shots" / "S01.mp4").is_file()
    assert (remake_job_dir(recent_done) / "generated_shots" / "S01.mp4").is_file()

    # 过期会话清理验证
    with _connect() as conn:
        conn.execute(
            "INSERT INTO remake_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            ("exp_tok_1", "u1", old_iso, old_iso),
        )
        conn.commit()
    assert cleanup_expired_sessions() == 1


def test_transforming_product_v2v_guard_and_micro_shot_pacing(monkeypatch, tmp_path):
    """回归验证工单 fb_20261226_094256_74c7d0 & fb_20261226_092752_f025fd（变形玩具单图坍缩 + 超短碎切镜 39 帧重复拖沓）：
    1. note_keeps_reference_product 精准识别「沿用参考变形机器人/原片产品」，不误伤「保留原声/保留原片金毛狗/运镜沿用原片」；
    2. <1.15s 快切短镜对齐 22 帧（0.92s）而非一律强拉 39 帧（1.625s），且 >=1.2s 原有帧网格断言 100% 保持不变；
    3. 沿用原片产品任务的 plan_draft.json 默认 reference_images=[]，save_remake_plan 拦截误挂静态产品图，放行原生 v2v / 纯替换角色图；
    4. 换品模式下变形玩具的闭合球壳过渡镜若同时挂展开态机器人单图并堆砌头盔/四肢词会被精准拦截，分阶段（闭合镜 v2v + 展开镜 rv2v）正常放行；
    5. composite_remake_masters 自动按底片真实时长裁掉超短镜尾帧冗余微动，成片总时长贴合原片节奏不膨胀。
    """
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_store import create_remake_job, note_keeps_reference_product
    from drama_studio.remake_worker import _choose_h3_grid_frames, composite_remake_masters

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    # 1. 备注语义判定精准性校验
    assert note_keeps_reference_product("顶部加英文钩子，换卧室背景，沿用参考变形机器人、外观颜色不变") is True
    assert note_keeps_reference_product("保留参考视频里的玩具，只换室外草坪场景") is True
    assert note_keeps_reference_product("不换产品，只换卧室背景") is True
    assert note_keeps_reference_product("保留发声玩具原声") is False
    assert note_keeps_reference_product("沿用原片运镜和节奏，产品换成橙色跳跳球") is False
    assert note_keeps_reference_product("只换客厅背景，保留原片金毛狗") is False
    assert note_keeps_reference_product("按上传的产品图，外观颜色不变，换室外背景") is False

    # 2. <1.15s 短镜对齐 22 帧网格校验
    for short_d in (0.50, 0.70, 0.97, 1.10):
        assert _choose_h3_grid_frames(short_d) == 22
    assert _choose_h3_grid_frames(1.20) == 39

    # 3. 构造「0.85s + 0.90s」两段高反差超短切镜参考视频与「沿用参考变形机器人」任务
    s1_short = tmp_path / "short_s1.mp4"
    s2_short = tmp_path / "short_s2.mp4"
    _make_demo_clip(s1_short, "#0f172a", 720, 1280, 0.85, 24)
    _make_demo_clip(s2_short, "#f8fafc", 720, 1280, 0.90, 24)
    micro_ref = tmp_path / "micro_ref.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(s1_short),
            "-i",
            str(s2_short),
            "-f",
            "lavfi",
            "-t",
            "1.75",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(micro_ref),
        ],
        check=True,
    )
    prod_png = tmp_path / "robot_expanded.png"
    Image.new("RGB", (256, 256), (235, 110, 40)).save(prod_png)

    keep_job = create_remake_job(
        micro_ref,
        prod_png,
        title="篮球变形机器人换背景",
        submitter="洪丽敏",
        mode="remix",
        note="顶部加英文钩子，换卧室背景，沿用参考变形机器人、外观颜色不变",
    )
    keep_jid = keep_job["job_id"]
    keep_pre = preprocess_remake_job(keep_jid)
    keep_root = remake_job_dir(keep_jid)

    prompt_txt = build_remake_analysis_prompt(keep_pre, keep_root)
    assert "原片产品保留模式" in prompt_txt
    assert "total_frames: 22" in prompt_txt
    brief_txt = (keep_root / "analysis_brief.md").read_text(encoding="utf-8")
    assert "原片产品保留模式" in brief_txt

    keep_draft = json.loads((keep_root / "plan_draft.json").read_text(encoding="utf-8"))
    assert len(keep_draft["shots"]) == 2
    assert all(s["total_frames"] == 22 for s in keep_draft["shots"])
    assert all(s["reference_images"] == [] for s in keep_draft["shots"])

    # 沿用原片产品模式下，若误把静态产品图塞入 reference_images 必须拦截
    bad_keep_plan = RemakePlan(
        job_id=keep_jid,
        mode="remix",
        shots=[
            RemakeShotPlan(
                shot_id="S01",
                source_video="source_shots/S01.mp4",
                total_frames=22,
                prompt="subject_definitions: <Subject 1> from <Picture 1> is a robot.\nsummary: Hands hold robot.",
                reference_images=["assets/product_clean.png"],
            )
        ],
    )
    with pytest.raises(ValueError) as keep_exc:
        save_remake_plan(keep_jid, bad_keep_plan, queue_render=False)
    assert "沿用原片产品" in str(keep_exc.value)

    # 原生 v2v（reference_images=[]）正常通过校验
    good_keep_plan = RemakePlan(
        job_id=keep_jid,
        mode="remix",
        shots=[
            RemakeShotPlan(
                shot_id=s["shot_id"],
                source_video=s["source_video"],
                total_frames=s["total_frames"],
                prompt=(
                    "subject_definitions: N/A (preserve original foreground hands and transforming toy from source video).\n"
                    "summary: First-person shot in a sunlit bedroom.\n"
                    "retention_analysis: Strictly preserve original foreground object transformation stage and replace background.\n"
                    "detailed_description: Cozy warm sunlit bedroom nightstand background.\n"
                    "overall_soundscape: Crisp plastic clicks.\n"
                    "non_diegetic_music: N/A"
                ),
                reference_images=[],
            )
            for s in keep_draft["shots"]
        ],
        subtitle=SubtitleOverlayPlan(enabled=False, bgm_volume=0.0, native_audio_volume=1.0),
    )
    save_remake_plan(keep_jid, good_keep_plan, queue_render=True)

    # 4. 换品模式下：变形玩具在闭合球体初始镜强绑展开态机器人图 + 堆砌全身机器人肢体词 -> 必须拦截；分阶段挂图放行
    swap_job = create_remake_job(
        micro_ref,
        prod_png,
        title="换蓝色篮球变形机器人",
        submitter="洪丽敏",
        mode="remix",
        note="换成蓝色篮球变形机器人，换卧室背景",
    )
    swap_jid = swap_job["job_id"]
    preprocess_remake_job(swap_jid)

    robot_subj1 = (
        "<Subject 1> from <Picture 1> is a compact palm-sized blue basketball transforming robot toy featuring "
        "molded pebbled blue shell panels, metallic grey chest, lime-green head with helmet crest and white visor eyes, "
        "articulated forearms, waist joints, knee guards, fists, silver thighs, and curved shin shells with feet."
    )
    bad_transform_plan = RemakePlan(
        job_id=swap_jid,
        mode="remix",
        shots=[
            RemakeShotPlan(
                shot_id="S01",
                source_video="source_shots/S01.mp4",
                total_frames=22,
                prompt=(
                    f"subject_definitions: {robot_subj1}\n"
                    "summary: Two adult hands hold the mostly closed basketball form of <Subject 1> and pry the seam.\n"
                    "detailed_description: Hands hold the nearly closed blue basketball sphere of <Subject 1>."
                ),
                reference_images=["assets/product_clean.png"],
            ),
            RemakeShotPlan(
                shot_id="S02",
                source_video="source_shots/S02.mp4",
                total_frames=22,
                prompt=(
                    f"subject_definitions: {robot_subj1}\n"
                    "summary: Hands present the fully transformed upright robot mode of <Subject 1>."
                ),
                reference_images=["assets/product_clean.png"],
            ),
        ],
    )
    with pytest.raises(ValueError) as tf_exc:
        save_remake_plan(swap_jid, bad_transform_plan, queue_render=False)
    assert "S01" in str(tf_exc.value)
    assert "闭合球体/外壳" in str(tf_exc.value)

    good_transform_plan = RemakePlan(
        job_id=swap_jid,
        mode="remix",
        shots=[
            RemakeShotPlan(
                shot_id="S01",
                source_video="source_shots/S01.mp4",
                total_frames=22,
                prompt=(
                    "subject_definitions: N/A (closed matte blue pebbled basketball shell toy held in hands).\n"
                    "summary: Two adult hands hold the closed blue pebbled basketball shell and pry the seam slightly.\n"
                    "detailed_description: Remains in its closed shell form with zero robot head or limbs exposed yet."
                ),
                reference_images=[],
            ),
            RemakeShotPlan(
                shot_id="S02",
                source_video="source_shots/S02.mp4",
                total_frames=22,
                prompt=(
                    f"subject_definitions: {robot_subj1}\n"
                    "summary: Hands present the fully transformed upright robot mode of <Subject 1>.\n"
                    "detailed_description: Fully transformed upright robot held over a warm bedroom nightstand."
                ),
                reference_images=["assets/product_clean.png"],
            ),
        ],
    )
    assert save_remake_plan(swap_jid, good_transform_plan, queue_render=True)["status"] == "queued_render"

    # 5. 模拟副机返回 1.625s（39 帧）长切片时，composite_remake_masters 自动按源切镜真实时长（~0.85s+0.90s=1.75s）裁掉无引导尾帧
    for sid, col in (("S01", "#0f766e"), ("S02", "#7c2d12")):
        _make_demo_clip(keep_root / "generated_shots" / f"{sid}.mp4", col, 736, 1280, 1.625, 24)
    clean_rel, _ = composite_remake_masters(keep_jid, good_keep_plan)
    out_meta = probe_media(keep_root / clean_rel)
    assert out_meta["has_audio"] is True
    assert 1.55 <= out_meta["duration_sec"] <= 1.95, f"超短镜合成后应贴合原片 ~1.75s 而非膨胀到 3.25s，实测 {out_meta['duration_sec']:.3f}s"


def test_multicolor_cooccurrence_and_wardrobe_only_v2v_guard(monkeypatch, tmp_path):
    """回归验证工单 fb_20261228_091432_01b1ce（rm_20261226_143012_58c85d ·「换一个鞋子，其他都保持不变」+ 红绿玫粉三球同框 S01 串色）：
    1. note_keeps_reference_product 精准识别「换一个鞋子，其他都保持不变」及「仅换鞋子，保留原片红绿粉三个球各自颜色，勿改玩具颜色」，不误伤正常换品备注；
    2. 仅换鞋衣配饰且其他不变的任务在 plan_draft.json 默认 reference_images=[] 走 v2v，save_remake_plan 拦截误挂静态产品图；
    3. 即使备注简写为「换白色运动鞋」（未触发全局 keep_ref_product），save_remake_plan 也会静态拦截：
       (a) 提示词写 Swap only the person's footwear/clothing 却仍挂载静态产品参考图；
       (b) 同款异色多件同框时，<Subject 1>（如玫粉色展开飞碟参考图）在本镜处于折叠圆球态，而同框存在另一颜色展开飞碟（如 red flat flower-shaped saucer），防止 H3 按展开形状把参考图颜色错染到异色飞碟上；
    4. 单品正常替换、目标颜色自身已展开为飞碟的多色同框镜及纯 v2v 镜正常放行零误伤。
    """
    from drama_studio import config as ds_config
    from drama_studio.remake_agent import build_remake_analysis_prompt
    from drama_studio.remake_store import create_remake_job, note_keeps_reference_product

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    # 1. 备注语义识别与边界防误伤校验
    assert note_keeps_reference_product("换一个鞋子，其他都保持不变") is True
    assert note_keeps_reference_product("只换鞋子，其他不变") is True
    assert note_keeps_reference_product("除了换一双白色运动鞋，其余都保持不变") is True
    assert note_keeps_reference_product("仅换鞋子，保留原片红绿粉三个球各自颜色，勿改玩具颜色") is True
    assert note_keeps_reference_product("换件衣服，不要改玩具") is True
    assert note_keeps_reference_product("原片三个球颜色保持不变") is True

    assert note_keeps_reference_product("只换产品，其他都保持不变") is False
    assert note_keeps_reference_product("换一个鞋子，产品换成蓝色飞碟球") is False
    assert note_keeps_reference_product("按上传的产品图，外观颜色不变，换室外背景") is False
    assert note_keeps_reference_product("换室外草坪背景，不要改产品颜色") is False
    assert note_keeps_reference_product("保留原片球的弹跳动作") is False
    assert note_keeps_reference_product("只换客厅背景，保留原片金毛狗") is False

    # 2. 还原工单现场备注「换一个鞋子，其他都保持不变」全链路路由校验
    ref_mp4 = tmp_path / "ref_three_balls.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_jpg = tmp_path / "pink_saucer_open.jpg"
    Image.new("RGB", (256, 256), (245, 70, 165)).save(prod_jpg, format="JPEG")

    shoe_job = create_remake_job(
        ref_mp4,
        prod_jpg,
        title="主图09 · 纯换品 · 1226-1430",
        submitter="洪丽敏",
        mode="swap",
        audio_mode="preserve_source",
        note="换一个鞋子，其他都保持不变",
    )
    shoe_jid = shoe_job["job_id"]
    shoe_pre = preprocess_remake_job(shoe_jid)
    shoe_root = remake_job_dir(shoe_jid)

    prompt_txt = build_remake_analysis_prompt(shoe_pre, shoe_root)
    assert "原片产品保留模式: **已开启**" in prompt_txt
    assert "同款多色同框防串色" in prompt_txt
    brief_txt = (shoe_root / "analysis_brief.md").read_text(encoding="utf-8")
    assert "原片产品保留模式" in brief_txt
    assert "同款多色同框防串色" in brief_txt

    shoe_draft = json.loads((shoe_root / "plan_draft.json").read_text(encoding="utf-8"))
    assert all(s["reference_images"] == [] for s in shoe_draft["shots"])
    s0 = shoe_draft["shots"][0]

    pink_saucer_subj1 = (
        "<Subject 1> is the hot-pink six-petal transforming pop-up ball-to-saucer toy shown in <Picture 1>, "
        "adult-palm-sized when folded into a compact round sphere (about 14cm diameter) and flat disc-sized when pressed open "
        "into a flower-shaped saucer (about 22cm across), featuring a hexagonal hot-pink center cap with a bright circular yellow button, "
        "six curved hot-pink petals with molded diagonal parallel rib grooves, black outer edge bumpers, and bright yellow inner rim accents."
    )

    with pytest.raises(ValueError) as keep_exc:
        save_remake_plan(
            shoe_jid,
            RemakePlan(
                job_id=shoe_jid,
                mode="swap",
                shots=[
                    RemakeShotPlan(
                        shot_id=s0["shot_id"],
                        source_video=s0["source_video"],
                        total_frames=s0["total_frames"],
                        prompt=f"subject_definitions:\n{pink_saucer_subj1}\nsummary:\nSwap footwear.\ndetailed_description:\nSneaker steps on saucer.",
                        reference_images=["assets/product_clean.jpg"],
                    )
                ],
            ),
            queue_render=False,
        )
    assert "沿用原片产品" in str(keep_exc.value)

    good_v2v_plan = RemakePlan(
        job_id=shoe_jid,
        mode="swap",
        audio_source="source",
        shots=[
            RemakeShotPlan(
                shot_id=s["shot_id"],
                source_video=s["source_video"],
                total_frames=s["total_frames"],
                prompt=(
                    "subject_definitions:\nNo product reference image is used; preserve all original toys and their exact colors from the source video.\n"
                    "summary:\nSwap only the person's footwear to a white-and-navy low-top leather sneaker while keeping the red flat saucer, neon green ball, and hot-pink ball unchanged.\n"
                    "retention_analysis:\nStrictly preserve all three toys' exact colors, folding stages, and bounce timing from the source video.\n"
                    "detailed_description:\nA foot in light blue jeans wearing a clean white-and-navy sneaker presses the red flat flower-shaped saucer while the hot-pink and neon green folded balls stay unchanged on the beige carpet.\n"
                    "overall_soundscape:\nSoft indoor footstep on carpet.\n"
                    "non_diegetic_music: N/A"
                ),
                reference_images=[],
            )
            for s in shoe_draft["shots"]
        ],
    )
    assert save_remake_plan(shoe_jid, good_v2v_plan, queue_render=True)["status"] == "queued_render"

    # 3. 即使备注仅写「换白色运动鞋」（未触发全局 keep_ref_product），静态护栏依然精准拦截两类串色方案
    partial_job = create_remake_job(
        ref_mp4,
        prod_jpg,
        title="简短换鞋备注多色同框",
        submitter="洪丽敏",
        mode="swap",
        note="换白色运动鞋",
    )
    partial_jid = partial_job["job_id"]
    preprocess_remake_job(partial_jid)
    partial_draft = json.loads((remake_job_dir(partial_jid) / "plan_draft.json").read_text(encoding="utf-8"))
    ps0, ps1 = partial_draft["shots"][0], partial_draft["shots"][1]

    # 3a. 拦截「Swap only the person's footwear ...」却仍挂载静态产品参考图
    with pytest.raises(ValueError) as wardrobe_exc:
        save_remake_plan(
            partial_jid,
            RemakePlan(
                job_id=partial_jid,
                mode="swap",
                shots=[
                    RemakeShotPlan(
                        shot_id=ps0["shot_id"],
                        source_video=ps0["source_video"],
                        total_frames=ps0["total_frames"],
                        prompt=(
                            f"subject_definitions:\n{pink_saucer_subj1}\n"
                            "summary:\nSwap only the person's footwear from the beige boot to a white sneaker while keeping all three pop-up toys identical to the source video.\n"
                            "detailed_description:\nThe white sneaker presses <Subject 1> flat open into its six-petal saucer form."
                        ),
                        reference_images=["assets/product_clean.jpg"],
                    )
                ],
            ),
            queue_render=False,
        )
    assert "仅替换鞋子/服饰配件" in str(wardrobe_exc.value)

    # 3b. 拦截同款异色多件同框串色：<Subject 1>（玫粉色展开参考图）处于折叠圆球态，而同框存在红色展开飞碟
    with pytest.raises(ValueError) as cross_dye_exc:
        save_remake_plan(
            partial_jid,
            RemakePlan(
                job_id=partial_jid,
                mode="swap",
                shots=[
                    RemakeShotPlan(
                        shot_id=ps0["shot_id"],
                        source_video=ps0["source_video"],
                        total_frames=ps0["total_frames"],
                        prompt=(
                            f"subject_definitions:\n{pink_saucer_subj1}\n"
                            "summary:\nTop-down living room view with a white sneaker stepping onto the red saucer next to <Subject 1>.\n"
                            "retention_analysis:\nPreserve top-down camera framing and foot press timing.\n"
                            "detailed_description:\nA person's right leg wearing a white sneaker steps down onto the red flat flower-shaped saucer toy, "
                            "while just above it sit the neon green pop-up ball and <Subject 1> in its compact folded round ball state on the beige carpet."
                        ),
                        reference_images=["assets/product_clean.jpg"],
                    )
                ],
            ),
            queue_render=False,
        )
    assert "另一颜色的展开态飞碟" in str(cross_dye_exc.value)
    assert "red flat flower-shaped saucer toy" in str(cross_dye_exc.value)

    # 4. 合法正例零误伤校验：S01 异色展开冲突镜走 v2v，S02 目标色自身已展开为飞碟（或单品替换掉 original red flat saucer）正常走 rv2v
    mixed_valid_plan = RemakePlan(
        job_id=partial_jid,
        mode="swap",
        shots=[
            RemakeShotPlan(
                shot_id=ps0["shot_id"],
                source_video=ps0["source_video"],
                total_frames=ps0["total_frames"],
                prompt=(
                    "subject_definitions:\nNo product reference image is used in this shot.\n"
                    "summary:\nWhite sneaker steps onto the red flat saucer while the hot-pink and green folded balls stay unchanged.\n"
                    "detailed_description:\nA white sneaker presses the red flat flower-shaped saucer toy on the beige carpet."
                ),
                reference_images=[],
            ),
            RemakeShotPlan(
                shot_id=ps1["shot_id"],
                source_video=ps1["source_video"],
                total_frames=ps1["total_frames"],
                prompt=(
                    f"subject_definitions:\n{pink_saucer_subj1}\n"
                    "summary:\nKeep indoor physics identical while preserving <Subject 1> flattened open on the carpet.\n"
                    "retention_analysis:\nReplace the original red flat saucer toy if needed while keeping <Subject 1> faithful to <Picture 1>.\n"
                    "detailed_description:\n<Subject 1> lies flattened open in its full six-petal flower-shaped saucer form in the lower foreground next to the neon green flat saucer."
                ),
                reference_images=["assets/product_clean.jpg"],
            ),
        ],
    )
    assert save_remake_plan(partial_jid, mixed_valid_plan, queue_render=True)["status"] == "queued_render"


def test_explicit_product_action_anchor_guard_and_dynamic_effort(monkeypatch, tmp_path):
    """验证接单优化全链路：
    1) 显式 product_action='keep_ref_product' 支持免传产品图直接建单并锁定原生 v2v；
    2) plan.product_anchor 自动跨镜同步 <Subject 1> 模具定义 + 自动注入单实例防重影句；
    3) Prompt 按场景动态裁剪瘦身，且 >=8 镜长单 / transforming_swap 自动升档 effort='high'。
    """
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_agent import build_remake_analysis_prompt, trigger_orca_agent_for_job
    from drama_studio.remake_store import create_remake_job, load_remake_plan, update_remake_job
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_MODEL", "gemini-helium")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_EFFORT", "medium")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_eff_coord")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_eff_fixed")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    ref_mp4 = tmp_path / "ref_action.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_action.png"
    Image.new("RGB", (256, 256), (30, 120, 240)).save(prod_png)

    try:
        with TestClient(app) as client:
            _register_and_login(client, "pa_user", "pass1234", "测试员")

            # 1. 显式沿用原片产品模式：不上传产品图、不选产品库也能正常建单
            with ref_mp4.open("rb") as vf:
                r_keep = client.post(
                    "/api/remake/jobs",
                    files={"reference_video": ("ref_keep.mp4", vf, "video/mp4")},
                    data={
                        "title": "免产品图保原品测试",
                        "mode": "remix",
                        "product_action": "keep_ref_product",
                        "note": "更换背景为美式阳光草坪，口播换英文",
                    },
                )
            assert r_keep.status_code == 200, r_keep.text
            keep_job = r_keep.json()
            assert keep_job["product_action"] == "keep_ref_product"
            assert keep_job["product_image_rel"] == ""

            keep_pre = preprocess_remake_job(keep_job["job_id"])
            keep_root = remake_job_dir(keep_job["job_id"])
            keep_draft = json.loads((keep_root / "plan_draft.json").read_text(encoding="utf-8"))
            assert all(s["reference_images"] == [] for s in keep_draft["shots"])
            keep_prompt = build_remake_analysis_prompt(keep_pre, keep_root)
            assert "原片产品保留模式: **已开启**" in keep_prompt
            assert "product_clean.png" not in keep_prompt
            assert "sphere silhouette" not in keep_prompt  # 沿用原品模式不灌输无关换品剪影规则

        # 2. 常规单品换品：验证顶层 product_anchor 自动补全 S02 漏写模具特征 + 自动追加单实例防重影约束
        swap_job = create_remake_job(
            ref_mp4,
            prod_png,
            title="蓝球换品锚点单",
            submitter="测试员",
            mode="swap",
            product_size_spec="直径5.5cm",
            product_action="swap_product",
        )
        swap_pre = preprocess_remake_job(swap_job["job_id"])
        swap_root = remake_job_dir(swap_job["job_id"])
        swap_prompt = build_remake_analysis_prompt(swap_pre, swap_root)
        # 常规非变形单品不注入变形机器人头盔/护目镜冗余规则
        assert "头盔/护目镜" not in swap_prompt
        assert "product_anchor" in swap_prompt

        swap_draft = json.loads((swap_root / "plan_draft.json").read_text(encoding="utf-8"))
        s0, s1 = swap_draft["shots"][0], swap_draft["shots"][1]
        anchor_text = (
            "a compact 5.5 cm diameter royal-blue interactive pet jumping ball "
            "(ping-pong-ball sized, smaller than a cat's paw), featuring molded geometric hexagonal grooves and a glowing cyan LED ring"
        )
        anchored_plan = RemakePlan(
            job_id=swap_job["job_id"],
            mode="swap",
            product_anchor=anchor_text,
            shots=[
                RemakeShotPlan(
                    shot_id=s0["shot_id"],
                    source_video=s0["source_video"],
                    total_frames=s0["total_frames"],
                    prompt=(
                        f"subject_definitions:\n<Subject 1> (from <Picture 1>): {anchor_text}\n"
                        "summary:\nClose-up of a dog playing with <Subject 1>.\n"
                        "detailed_description:\nThe ball rolls across the lawn matching the source video.\n"
                        "overall_soundscape:\nSoft grass rustling."
                    ),
                    reference_images=["assets/product_clean.png"],
                ),
                RemakeShotPlan(
                    shot_id=s1["shot_id"],
                    source_video=s1["source_video"],
                    total_frames=s1["total_frames"],
                    # 模拟 AI 在第 2 镜漏写模具纹理特征（仅写简短蓝球），验证 product_anchor 自动补全
                    prompt=(
                        "subject_definitions:\n<Subject 1> (from <Picture 1>): a compact 5.5 cm blue ball.\n"
                        "summary:\nMedium shot of the dog chasing <Subject 1>.\n"
                        "detailed_description:\nThe blue ball bounces naturally at distance.\n"
                        "overall_soundscape:\nSoft outdoor ambience."
                    ),
                    reference_images=["assets/product_clean.png"],
                ),
            ],
        )
        saved = save_remake_plan(swap_job["job_id"], anchored_plan, queue_render=True)
        assert saved["status"] == "queued_render"
        persisted = load_remake_plan(swap_job["job_id"])
        assert "molded geometric hexagonal grooves" in persisted.shots[1].prompt
        assert "zero duplicate foreground copies" in persisted.shots[0].prompt
        assert "zero duplicate foreground copies" in persisted.shots[1].prompt

        # 3. 复杂单（transforming_swap 或 >=8 镜长单）自动升档 effort='high'，普通短单维持 medium
        seen_cmds: list[list[str]] = []

        def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
            seen_cmds.append(list(cmd))
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": f"ctx_eff_{len(seen_cmds)}",
                            "taskId": f"task_eff_{len(seen_cmds)}",
                            "runId": "run_eff_fixed",
                            "state": "ready",
                            "mode": "structured",
                            "terminal": f"term_eff_{len(seen_cmds)}",
                        },
                    }
                ),
                stderr="",
            )

        monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)
        remake_agent.reset_worker_start_cooldown()
        monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 0.0)

        # 短单 swap_product -> 保持 medium
        rec_short = trigger_orca_agent_for_job(swap_job["job_id"])
        assert rec_short["worker_effort"] == "medium"

        # 变形单 transforming_swap -> 自动升档 high，且 Prompt 包含变形防坍缩规则
        tf_job = create_remake_job(
            ref_mp4,
            prod_png,
            title="变形飞碟球换品单",
            submitter="测试员",
            mode="swap",
            product_action="transforming_swap",
        )
        tf_pre = preprocess_remake_job(tf_job["job_id"])
        tf_prompt = build_remake_analysis_prompt(tf_pre, remake_job_dir(tf_job["job_id"]))
        assert "变形/多形态双阶段" in tf_prompt
        rec_tf = trigger_orca_agent_for_job(tf_job["job_id"])
        assert rec_tf["worker_effort"] == "high"

        # 长视频（shots_total >= 8）-> 自动升档 high
        update_remake_job(swap_job["job_id"], shots_total=10)
        rec_long = trigger_orca_agent_for_job(swap_job["job_id"])
        assert rec_long["worker_effort"] == "high"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
