"""局域网极简复刻工作台端到端测试：覆盖上传交单、本机切镜、计划提交、副机 t2i/rv2v、断点续跑与双母版合成下载。"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import httpx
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
from drama_studio.web.app import app


def _make_two_scene_reference_video(out_path: Path) -> None:
    """用 FFmpeg 生成一段带明显切镜的两场景竖屏参考视频（共 4 秒，含音轨）。"""
    with tempfile.TemporaryDirectory() as td:
        p1 = Path(td) / "s1.mp4"
        p2 = Path(td) / "s2.mp4"
        _make_demo_clip(p1, "#1e3a8a", 720, 1280, 2.0, 24)
        _make_demo_clip(p2, "#b45309", 720, 1280, 2.0, 24)
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(p1),
            "-i",
            str(p2),
            "-f",
            "lavfi",
            "-t",
            "4.0",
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
            str(out_path),
        ]
        subprocess.run(cmd, check=True)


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


def test_remake_workbench_full_lifecycle():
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
                assert "AI 短剧带货工作台" in r_home.text

                r_studio = client.get("/studio")
                assert r_studio.status_code == 200
                assert "AI 短剧带货工作台" in r_studio.text

                r_info = client.get("/api/remake/info")
                assert r_info.status_code == 200
                assert "lan_url" in r_info.json()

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


def test_product_library_crud_and_submit_by_product_id():
    created_pid: str | None = None
    created_jid: str | None = None
    from drama_studio.remake_store import delete_product
    from drama_studio.remake_worker import worker_manager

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
