"""局域网极简复刻工作台端到端测试：覆盖上传交单、本机切镜、计划提交、副机 t2i/rv2v、断点续跑与双母版合成下载。"""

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


@pytest.fixture(autouse=True)
def _isolate_intake_state_file(monkeypatch, tmp_path):
    """隔离接单开关文件，避免线上暂停接单影响常规自动化回归测试，也避免测试污染线上状态。"""
    monkeypatch.setattr(web_app_module, "INTAKE_STATE_FILE", tmp_path / "intake_state.json")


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


def _register_and_login(client: TestClient, username: str, password: str, display_name: str = "") -> dict:
    r = client.post(
        "/api/auth/register",
        json={"username": username, "password": password, "display_name": display_name or username},
    )
    assert r.status_code == 200, r.text
    return r.json()["user"]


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


def test_auto_orca_agent_dispatch_and_timeout_recovery(monkeypatch, tmp_path):
    """验证第 2 步自动唤起 Orca 智能体、防 TODO 占位提交、超时释放与免重切重试。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import (
        create_remake_job,
        fail_stale_analyzing_jobs,
        mark_remake_job_failed,
        retry_remake_job,
        update_remake_job,
    )
    from drama_studio.remake_worker import dispatch_remake_agent_analysis, worker_manager

    job_id: str | None = None
    captured_cmds: list[list[str]] = []

    def fake_run(cmd, timeout_sec=45.0):
        captured_cmds.append(list(cmd))
        payload = {
            "id": "req-1",
            "ok": True,
            "result": {
                "launch": {
                    "outcome": {
                        "kind": "structured",
                        "handle": "orca_session_id:test-agent-session-001",
                    },
                    "prompt": {"outcome": "journaled"},
                }
            },
        }
        return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_run)
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_BOT_NAME", "")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_SURFACE", "chat")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    ref_mp4 = tmp_path / "ref_agent.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_agent.png"
    Image.new("RGB", (128, 128), (220, 90, 40)).save(prod_png)

    try:
        created = create_remake_job(
            reference_video_src=ref_mp4,
            product_image_src=prod_png,
            title="智能体自动接单测试",
            submitter="测试员",
            mode="swap",
            note="换橙色跳跳球",
        )
        job_id = created["job_id"]
        pre = preprocess_remake_job(job_id)
        assert pre["status"] == "waiting_analysis"

        # 1. 通过 Web 接口手动/自动触发 Orca 智能体分析
        with TestClient(app) as client:
            _register_and_login(client, "admin_agent", "pass1234", "测试管理员")
            r_info = client.get("/api/remake/info")
            assert r_info.status_code == 200
            assert "auto_agent" in r_info.json()

            r_ana = client.post(f"/api/remake/jobs/{job_id}/analyze")
            assert r_ana.status_code == 200
            ana_job = r_ana.json()
            assert ana_job["status"] == "analyzing"
            assert ana_job["agent_session_id"] == "orca_session_id:test-agent-session-001"

        assert len(captured_cmds) == 1
        cmd = captured_cmds[0]
        assert cmd[0] == "orca.exe"
        assert cmd[1:3] == ["agent", "launch"]
        assert "--agent" in cmd and "--prompt" in cmd and "--json" in cmd
        prompt_text = cmd[cmd.index("--prompt") + 1]
        assert job_id in prompt_text
        assert "SKILL.md" in prompt_text
        assert f"remake-submit-plan {job_id}" in prompt_text
        assert f"remake-fail {job_id}" in prompt_text

        root = remake_job_dir(job_id)
        dispatch_json = json.loads((root / "agent_dispatch.json").read_text(encoding="utf-8"))
        assert dispatch_json["session_id"] == "orca_session_id:test-agent-session-001"

        # 2. 校验 TODO 占位词拦截
        draft = json.loads((root / "plan_draft.json").read_text(encoding="utf-8"))
        bad_plan = RemakePlan.model_validate(draft)
        try:
            save_remake_plan(job_id, bad_plan, queue_render=True)
            assert False, "应拦截含 TODO 占位的 plan.json"
        except ValueError as exc:
            assert "TODO" in str(exc)

        # 3. 模拟分析超时释放 -> failed，点重试免重切回到 waiting_analysis
        update_remake_job(job_id, status="analyzing")
        from drama_studio.remake_store import _connect

        with _connect() as conn:
            conn.execute(
                "UPDATE remake_jobs SET updated_at = '2020-01-01T00:00:00+00:00' WHERE job_id = ?",
                (job_id,),
            )
            conn.commit()
        assert fail_stale_analyzing_jobs(60) == 1
        assert get_remake_job(job_id)["status"] == "failed"

        retried = retry_remake_job(job_id)
        assert retried["status"] == "waiting_analysis"

        # 4. 验证智能体显式报障 -> failed
        failed = mark_remake_job_failed(job_id, "产品图严重模糊无法识别")
        assert failed["status"] == "failed"
        assert "产品图严重模糊" in failed["error_text"]

        # 5. 验证重新派发后提交合法 plan.json 可直接推进 queued_render
        dispatched = dispatch_remake_agent_analysis(job_id)
        assert dispatched["status"] == "analyzing"
        good_shots = [
            RemakeShotPlan(
                shot_id=s["shot_id"],
                source_video=s["source_video"],
                total_frames=s["total_frames"],
                prompt="subject_definitions:\n<Subject 1>: orange ball\nnon_diegetic_music: N/A",
                reference_images=s["reference_images"],
            )
            for s in draft["shots"]
        ]
        queued = save_remake_plan(job_id, RemakePlan(job_id=job_id, mode="swap", shots=good_shots), queue_render=True)
        assert queued["status"] == "queued_render"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
        if job_id is not None:
            try:
                delete_remake_job(job_id)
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


def test_frontend_version_consistency():
    """强制校验前端单源版本号（version.json）与 HTML/JS 引用完全一致，防止忘记升级版本号或漏写更新日志。"""
    import re
    from drama_studio.web.app import STATIC_DIR

    ver_file = STATIC_DIR / "version.json"
    assert ver_file.exists(), "缺少 drama_studio/web/static/version.json"
    data = json.loads(ver_file.read_text(encoding="utf-8"))
    ver = data["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver), f"版本号必须符合 SemVer (X.Y.Z): {ver}"
    releases = data.get("releases") or []
    assert releases and releases[0]["version"] == ver, "releases[0].version 必须与顶层 version 一致"
    assert releases[0].get("changes"), "最新版本必须填写至少一条更新说明"

    remake_html = (STATIC_DIR / "remake.html").read_text(encoding="utf-8")
    assert f'/static/remake.css?v={ver}' in remake_html
    assert f'/static/remake.js?v={ver}' in remake_html

    index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert f'/static/styles.css?v={ver}' in index_html
    assert f'/static/app.js?v={ver}' in index_html

    remake_js = (STATIC_DIR / "remake.js").read_text(encoding="utf-8")
    assert f'const FRONTEND_VERSION = "{ver}";' in remake_js

    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert f'const FRONTEND_VERSION = "{ver}";' in app_js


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


def test_agent_session_fast_check_quota_and_early_exit(monkeypatch, tmp_path):
    """验证第一层智能体会话快检：兼容提取 session_id、working 不误杀、无额度立刻快失败、普通 done 二次确认。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job, update_remake_job
    from drama_studio.remake_worker import check_analyzing_jobs_fast

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")

    # 1. 验证 _extract_launch_receipt 兼容多种 Orca 返回格式（含直接 result.outcome.handle 与裸 UUID）
    r1 = remake_agent._extract_launch_receipt(
        {"result": {"outcome": {"kind": "chat", "handle": "c3563d4a-a23a-4ad8-b55c-68a30e90de52"}}}
    )
    assert r1["session_id"] == "orca_session_id:c3563d4a-a23a-4ad8-b55c-68a30e90de52"

    ref_mp4 = tmp_path / "ref.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (64, 64), (10, 120, 220)).save(prod_png)

    j_work = create_remake_job(ref_mp4, prod_png, title="运行中任务", submitter="测试", mode="swap")["job_id"]
    j_quota = create_remake_job(ref_mp4, prod_png, title="额度耗尽任务", submitter="测试", mode="swap")["job_id"]
    j_done = create_remake_job(ref_mp4, prod_png, title="提前结束任务", submitter="测试", mode="swap")["job_id"]

    update_remake_job(j_work, status="analyzing", agent_session_id="orca_session_id:11111111-1111-1111-1111-111111111111")
    update_remake_job(j_quota, status="analyzing", agent_session_id="orca_session_id:22222222-2222-2222-2222-222222222222")
    update_remake_job(j_done, status="analyzing", agent_session_id="orca_session_id:33333333-3333-3333-3333-333333333333")

    def fake_orca(cmd, timeout_sec=12.0):
        sid = cmd[3]
        if "11111111" in sid:
            payload = {"ok": True, "result": {"places": [{"state": "working", "lastAssistantMessage": None}]}}
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "22222222" in sid:
            if cmd[2] == "show":
                payload = {
                    "ok": True,
                    "result": {
                        "places": [{"state": "error", "lastAssistantMessage": "HTTP 429 quota exceeded: 额度已用完"}]
                    },
                }
                return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "33333333" in sid:
            payload = {
                "ok": True,
                "result": {"places": [{"state": "done", "lastAssistantMessage": "我无法读取参考视频"}]},
            }
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        return sp.CompletedProcess(cmd, 1, stdout="", stderr="not found")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    hits: dict[str, int] = {}
    # 第一次快检（grace_sec=0 跳过宽限期）：额度耗尽立即失败；done 首次记 1 次不误杀；working 保持不变
    n1 = check_analyzing_jobs_fast(grace_sec=0.0, terminal_hits=hits)
    assert n1 == 1
    assert get_remake_job(j_work)["status"] == "analyzing"
    q_job = get_remake_job(j_quota)
    assert q_job["status"] == "failed"
    assert "额度不足" in q_job["error_text"]
    assert get_remake_job(j_done)["status"] == "analyzing"

    # 第二次快检：done 连续 2 次确认未提交 plan.json -> 快速失败释放队列
    n2 = check_analyzing_jobs_fast(grace_sec=0.0, terminal_hits=hits)
    assert n2 == 1
    assert get_remake_job(j_work)["status"] == "analyzing"
    d_job = get_remake_job(j_done)
    assert d_job["status"] == "failed"
    assert "未提交 plan.json" in d_job["error_text"]
    assert "无法读取参考视频" in d_job["error_text"]


def test_orca_bot_dispatch_mode_and_errors(monkeypatch, tmp_path):
    """验证 REMAKE_AGENT_BOT_NAME 专属 Bot 派单：解析 Bot 工作空间、归一化会话 ID、暂停/缺失拦截。"""
    import subprocess as sp
    import pytest
    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job, remake_job_dir
    from drama_studio.remake_worker import dispatch_remake_agent_analysis

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_BOT_NAME", "复刻接单员")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_SURFACE", "chat")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")

    ref_mp4 = tmp_path / "ref_bot.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_bot.png"
    Image.new("RGB", (64, 64), (200, 140, 20)).save(prod_png)
    job = create_remake_job(ref_mp4, prod_png, title="宠物球Bot派单", submitter="小东", mode="swap")
    job_id = job["job_id"]

    # 1. 正常 Bot 派单：bot list + worktree ps + agent launch
    calls: list[list[str]] = []

    def fake_ok(cmd, timeout_sec=15.0):
        calls.append(list(cmd))
        if cmd[1:3] == ["bot", "list"]:
            payload = {
                "ok": True,
                "result": {
                    "bots": [
                        {"id": "bot-uuid-1", "name": "复刻接单员", "agent": "antigravity", "paused": False}
                    ]
                },
            }
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[1:3] == ["worktree", "ps"]:
            payload = {
                "ok": True,
                "result": {
                    "worktrees": [
                        {
                            "workspaceKind": "folder-workspace",
                            "worktreeId": "folder:deb6b9ce-24b7-4904-b8b9-b94b2b8f00a3",
                            "bot": "复刻接单员",
                            "botHome": True,
                            "displayName": "复刻接单员",
                        }
                    ]
                },
            }
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[1:3] == ["agent", "launch"]:
            payload = {
                "ok": True,
                "result": {
                    "outcome": {
                        "kind": "structured",
                        "sessionId": "9336b385-023e-45ef-9999-aa9bf4b4191a",
                        "handle": "structured-agent-session-9336b385-023e-45ef-9999-aa9bf4b4191a",
                    },
                    "prompt": {"outcome": "journaled"},
                },
            }
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_ok)
    updated = dispatch_remake_agent_analysis(job_id)
    assert updated["status"] == "analyzing"
    assert updated["agent_session_id"] == "orca_session_id:9336b385-023e-45ef-9999-aa9bf4b4191a"
    assert "复刻接单员" in updated["progress_text"]

    launch_cmd = [c for c in calls if c[1:3] == ["agent", "launch"]][0]
    assert launch_cmd[launch_cmd.index("--worktree") + 1] == "folder:deb6b9ce-24b7-4904-b8b9-b94b2b8f00a3"
    prompt_txt = launch_cmd[launch_cmd.index("--prompt") + 1]
    assert prompt_txt.startswith(f"【复刻接单】{job_id} | 宠物球Bot派单")
    assert "uv --directory" in prompt_txt

    dispatch_json = json.loads((remake_job_dir(job_id) / "agent_dispatch.json").read_text(encoding="utf-8"))
    assert dispatch_json["dispatch_mode"] == "bot"
    assert dispatch_json["bot_name"] == "复刻接单员"
    assert dispatch_json["session_id"] == "orca_session_id:9336b385-023e-45ef-9999-aa9bf4b4191a"

    # 2. Bot 暂停拦截
    def fake_paused(cmd, timeout_sec=15.0):
        payload = {
            "ok": True,
            "result": {"bots": [{"id": "bot-uuid-1", "name": "复刻接单员", "agent": "antigravity", "paused": True}]},
        }
        return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_paused)
    with pytest.raises(remake_agent.RemakeAgentError, match="暂停"):
        remake_agent.trigger_orca_agent_for_job(job_id)

    # 3. Bot 不存在拦截
    def fake_missing(cmd, timeout_sec=15.0):
        if cmd[1:3] == ["bot", "list"]:
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {"bots": []}}), stderr="")
        return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {"worktrees": []}}), stderr="")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_missing)
    with pytest.raises(remake_agent.RemakeAgentError, match="未找到"):
        remake_agent.trigger_orca_agent_for_job(job_id)


def test_quota_failure_30min_cooldown_and_auto_retry(monkeypatch, tmp_path):
    """验证无额度失败进入 30 分钟全局冷却、不误重试普通失败、满 30 分钟逐单试探及人工重试即时解除冷却。"""
    from datetime import datetime, timedelta, timezone
    from drama_studio import config as ds_config
    from drama_studio.remake_store import (
        _connect,
        create_remake_job,
        get_remake_job,
        mark_remake_job_failed,
        remake_job_dir,
        retry_remake_job,
        update_remake_job,
    )
    from drama_studio.remake_worker import (
        _mark_job_quota_failed,
        get_quota_cooldown_remaining_sec,
        requeue_due_quota_failed_jobs,
    )

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_QUOTA_RETRY_SEC", 1800)

    ref_mp4 = tmp_path / "ref_q.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_q.png"
    Image.new("RGB", (64, 64), (80, 160, 220)).save(prod_png)

    j1 = create_remake_job(ref_mp4, prod_png, title="无额度单1", submitter="测试", mode="swap")["job_id"]
    j2 = create_remake_job(ref_mp4, prod_png, title="无额度单2", submitter="测试", mode="swap")["job_id"]
    j_norm = create_remake_job(ref_mp4, prod_png, title="普通失败单", submitter="测试", mode="swap")["job_id"]
    # 模拟切镜已完成（retry_remake_job 回到 waiting_analysis）
    for jid in (j1, j2, j_norm):
        (remake_job_dir(jid) / "analysis_brief.md").write_text("# brief", encoding="utf-8")

    # 1. 普通失败不触发额度冷却也不被自动重试
    mark_remake_job_failed(j_norm, "产品图严重模糊")
    assert get_quota_cooldown_remaining_sec(1800) == 0.0
    assert requeue_due_quota_failed_jobs(1800) == 0

    # 2. j1 触发无额度失败 -> 进入 30 分钟冷却，期间不提前重试
    _mark_job_quota_failed(j1, detail="HTTP 429 quota exceeded", retry_interval_sec=1800)
    j1_row = get_remake_job(j1)
    assert j1_row["status"] == "failed"
    assert "自动重试" in j1_row["progress_text"]
    assert "每 30 分钟自动重试一次" in j1_row["error_text"]
    assert get_quota_cooldown_remaining_sec(1800) > 1700.0
    assert requeue_due_quota_failed_jobs(1800) == 0

    # 3. 人工点重试立即解除冷却（不强制干等 30 分钟）
    retried = retry_remake_job(j1)
    assert retried["status"] == "waiting_analysis"
    assert get_quota_cooldown_remaining_sec(1800) == 0.0

    # 4. 模拟 j1 与 j2 在 35 分钟前均因无额度失败 -> 满 30 分钟后仅按 FIFO 放回最早的 j1 试探
    _mark_job_quota_failed(j1, detail="429", retry_interval_sec=1800)
    _mark_job_quota_failed(j2, detail="429", retry_interval_sec=1800)
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=35)).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute("UPDATE remake_jobs SET updated_at = ? WHERE job_id IN (?, ?, ?)", (old_ts, j1, j2, j_norm))
        conn.commit()

    assert get_quota_cooldown_remaining_sec(1800) == 0.0
    assert requeue_due_quota_failed_jobs(1800) == 1
    assert get_remake_job(j1)["status"] == "waiting_analysis"
    assert get_remake_job(j2)["status"] == "failed"
    assert get_remake_job(j_norm)["status"] == "failed"

    # 5. j1 正在 analyzing 试探期间，不提前释放 j2
    update_remake_job(j1, status="analyzing")
    assert requeue_due_quota_failed_jobs(1800) == 0
    assert get_remake_job(j2)["status"] == "failed"

    # 6. j1 试探成功推进到 queued_render 后，立即放回 j2
    update_remake_job(j1, status="queued_render")
    assert requeue_due_quota_failed_jobs(1800) == 1
    assert get_remake_job(j2)["status"] == "waiting_analysis"
    assert get_remake_job(j_norm)["status"] == "failed"


def _make_tone_clip(out_path: Path, color: str, freq_hz: int, duration_sec: float = 1.6) -> None:
    """生成带指定频率纯音的竖屏测试视频，用于精确频谱校验原声/AI音轨路由。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=736x1280:d={duration_sec:.3f}:r=24",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=44100:duration={duration_sec:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)


def _dominant_freq_hz(video_path: Path, start_sec: float, dur_sec: float) -> float:
    """用 FFT 提取视频指定时间区间的主频率（Hz），用于客观验证音轨来源。"""
    import wave

    import numpy as np

    with tempfile.TemporaryDirectory() as td:
        wav_p = Path(td) / "seg.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{dur_sec:.3f}",
                "-i",
                str(video_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(wav_p),
            ],
            check=True,
        )
        with wave.open(str(wav_p), "rb") as wf:
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        spec = np.abs(np.fft.rfft(arr))
        freqs = np.fft.rfftfreq(arr.size, d=1.0 / sr)
        idx = int(np.argmax(spec[1:]) + 1)
        return float(freqs[idx])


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


def test_remake_analysis_prompt_token_guardrails(tmp_path):
    """验证接单 Bot 派单指令与拉片简报包含低耗防浪费护栏，避免重复读源码/整条视频/无效音频。"""
    from drama_studio.remake_agent import build_remake_analysis_prompt

    root = tmp_path / "rm_token_test"
    (root / "input").mkdir(parents=True)
    (root / "audio").mkdir(parents=True)
    (root / "assets").mkdir(parents=True)
    (root / "input" / "product.png").write_bytes(b"fake")
    (root / "audio" / "reference_audio.wav").write_bytes(b"fake")

    base_job = {
        "job_id": "rm_token_test",
        "title": "测试省流任务",
        "submitter": "小王",
        "mode": "remix",
        "audio_mode": "preserve_source",
        "audio_dedupe": True,
        "note": "换柯基",
        "shots_total": 5,
        "product_image_rel": "input/product.png",
        "reference_audio_rel": "audio/reference_audio.wav",
        "analysis_brief_rel": "analysis_brief.md",
        "contact_sheet_rel": "contact_sheet.jpg",
    }

    p_preserve = build_remake_analysis_prompt(base_job, root)
    assert "严禁" in p_preserve and "remake_store.py" in p_preserve
    assert "reference.mp4" in p_preserve
    assert "无需读取" in p_preserve and "reference_audio.wav" in p_preserve
    assert "subject_definitions" in p_preserve and "RemakePlan" in p_preserve

    p_ai = build_remake_analysis_prompt({**base_job, "audio_mode": "ai_generated"}, root)
    assert "无需读取" in p_ai

    p_auto = build_remake_analysis_prompt({**base_job, "audio_mode": "auto"}, root)
    assert "仅听这 1 次" in p_auto and "reference_audio.wav" in p_auto


def test_terminal_surface_launch_inspect_and_auto_close(monkeypatch, tmp_path):
    """验证方案 A：terminal 派单写入 agent_prompt.md、兼容 terminal show 快检，并在完单/失败后自动关闭标签页且幂等。"""
    import subprocess
    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job, get_remake_job, update_remake_job
    from drama_studio.remake_worker import cleanup_finished_agent_terminals, dispatch_remake_agent_analysis

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_BOT_NAME", "")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_SURFACE", "terminal")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_MODEL", "gemini-4-neon")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_EFFORT", "medium")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")

    ref_mp4 = tmp_path / "ref.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod.png"
    Image.new("RGB", (128, 128), (20, 120, 220)).save(prod_png)
    job = create_remake_job(
        reference_video_src=ref_mp4,
        product_image_src=prod_png,
        title="终端自动关闭测试",
        submitter="小王",
        mode="swap",
    )
    jid = job["job_id"]
    preprocess_remake_job(jid)

    calls: list[list[str]] = []

    def fake_orca(cmd: list[str], timeout_sec: float):
        calls.append(cmd)
        if cmd[1:3] == ["agent", "launch"]:
            assert "--surface" in cmd and cmd[cmd.index("--surface") + 1] == "terminal"
            prompt_val = cmd[cmd.index("--prompt") + 1]
            # terminal 引导词必须单行且不含反引号/引号，杜绝 PowerShell 转义坑
            assert "\n" not in prompt_val
            assert "`" not in prompt_val and '"' not in prompt_val
            assert "agent_prompt.md" in prompt_val
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "outcome": {
                                "kind": "terminal",
                                "handle": "term_test_auto_close_01",
                            }
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["terminal", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "terminal": {
                                "handle": "term_test_auto_close_01",
                                "connected": True,
                                "orphaned": False,
                                "preview": "Gemini Neon (Medium)\nGenerating...",
                            }
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["terminal", "read"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "terminal": {
                                "handle": "term_test_auto_close_01",
                                "tail": ["Gemini Neon (Medium)", "Generating..."],
                            }
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["terminal", "close"]:
            assert "--terminal" in cmd and "term_test_auto_close_01" in cmd and "--tab" in cmd
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"close": {"closeMode": "tab"}}}),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    # 1. 派单后应落盘 agent_prompt.md 并记录 term_ 句柄
    dispatched = dispatch_remake_agent_analysis(jid)
    assert dispatched["agent_session_id"] == "term_test_auto_close_01"
    assert (remake_job_dir(jid) / "agent_prompt.md").exists()

    # 2. analyzing 状态下 inspect 识别为运行中，且不会被误清理
    info = remake_agent.inspect_orca_agent_session("term_test_auto_close_01")
    assert info["reachable"] is True and info["is_finished"] is False and info["state"] == "running"
    assert cleanup_finished_agent_terminals(min_age_sec=0) == 0

    # 3. 完单进入 queued_render 后，自动关闭终端标签页并将句柄标为 closed:term_...（幂等不重复关）
    update_remake_job(jid, status="queued_render")
    assert cleanup_finished_agent_terminals(min_age_sec=0) == 1
    after = get_remake_job(jid)
    assert after["agent_session_id"] == "closed:term_test_auto_close_01"
    assert cleanup_finished_agent_terminals(min_age_sec=0) == 0
    close_calls = [c for c in calls if c[1:3] == ["terminal", "close"]]
    assert len(close_calls) == 1

    # 4. 模拟终端内遇到额度耗尽（仅出现在 terminal read tail 中，不在 6 行 preview 中）：快检应捕获并立刻关闭标签页
    from drama_studio.remake_worker import check_analyzing_jobs_fast

    update_remake_job(jid, status="analyzing", agent_session_id="term_quota_02")
    quota_closed: list[str] = []

    def fake_orca_quota(cmd: list[str], timeout_sec: float):
        if cmd[1:3] == ["terminal", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "terminal": {
                                "handle": "term_quota_02",
                                "connected": True,
                                "orphaned": False,
                                "preview": "────\n>\n────",
                            }
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["terminal", "read"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "terminal": {
                                "handle": "term_quota_02",
                                "tail": [
                                    "Error: You have reached your usage limit for this model.",
                                    "────",
                                    ">",
                                ],
                            }
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["terminal", "close"]:
            quota_closed.append(cmd[cmd.index("--terminal") + 1])
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"close": {"closeMode": "tab"}}}),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca_quota)
    assert check_analyzing_jobs_fast(grace_sec=0) == 1
    q_after = get_remake_job(jid)
    assert q_after["status"] == "failed"
    assert "额度不足" in q_after["error_text"]
    assert q_after["agent_session_id"] == "closed:term_quota_02"
    assert quota_closed == ["term_quota_02"]







