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
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "launch")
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
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "launch")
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
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "launch")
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


def test_managed_worker_dispatch_coordinator_reuse_and_auto_release(monkeypatch, tmp_path):
    """验证默认方案 A（受管 Worker）：协调器复用与自愈、spec-file 派单、完单优雅 release 与超时 worker-stop 兜底。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job, get_remake_job, remake_job_dir, update_remake_job
    from drama_studio.remake_worker import cleanup_finished_agent_terminals, dispatch_remake_agent_analysis

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "worker")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_MODEL", "gemini-helium")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_EFFORT", "medium")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_BOT_NAME", "复刻接单员")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    remake_agent.reset_worker_start_cooldown()

    status = remake_agent.get_auto_agent_status()
    assert status["dispatch_mode"] == "worker"
    assert status["surface"] == "worker"

    ref_mp4 = tmp_path / "ref_w.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_w.png"
    Image.new("RGB", (128, 128), (60, 130, 210)).save(prod_png)
    j1 = create_remake_job(ref_mp4, prod_png, title="受管Worker单1", submitter="小王", mode="swap")["job_id"]
    j2 = create_remake_job(ref_mp4, prod_png, title="受管Worker单2", submitter="小王", mode="swap")["job_id"]
    j3 = create_remake_job(ref_mp4, prod_png, title="受管Worker单3", submitter="小王", mode="swap")["job_id"]
    for jid in (j1, j2, j3):
        preprocess_remake_job(jid)

    state = {
        "coord_seq": 0,
        "run_seq": 0,
        "dispatch_seq": 0,
        "alive_terms": [],
        "fail_first_start_stale": False,
        "release_settled": {"ctx_w_01": True, "ctx_w_02": False},
    }
    calls: list[list[str]] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        calls.append(list(cmd))
        sub = cmd[1:3]
        if sub == ["terminal", "list"]:
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"terminals": list(state["alive_terms"])}}),
                stderr="",
            )
        if sub == ["terminal", "create"]:
            state["coord_seq"] += 1
            h = f"term_coord_{state['coord_seq']:02d}"
            state["alive_terms"].append(
                {
                    "handle": h,
                    "title": remake_agent.COORDINATOR_TERMINAL_TITLE,
                    "connected": True,
                    "orphaned": False,
                }
            )
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"terminal": {"handle": h}}}),
                stderr="",
            )
        if sub == ["orchestration", "run-create"]:
            state["run_seq"] += 1
            rid = f"run_remake_{state['run_seq']:02d}"
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"runId": rid}}),
                stderr="",
            )
        if sub == ["orchestration", "worker-start"]:
            assert "--spec-file" in cmd
            assert "--keep-open" not in cmd
            assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-helium"
            assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "medium"
            if state["fail_first_start_stale"]:
                state["fail_first_start_stale"] = False
                return sp.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "no_active_sender_terminal", "message": "stale handle"},
                        }
                    ),
                    stderr="",
                )
            state["dispatch_seq"] += 1
            did = f"ctx_w_{state['dispatch_seq']:02d}"
            tid = f"task_w_{state['dispatch_seq']:02d}"
            rid = cmd[cmd.index("--run") + 1] if "--run" in cmd else "run_auto"
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": did,
                            "taskId": tid,
                            "runId": rid,
                            "state": "ready",
                            "mode": "structured",
                            "terminal": f"structworker_{state['dispatch_seq']:02d}",
                            "workspace": "wt::tk-remake",
                        },
                    }
                ),
                stderr="",
            )
        if sub == ["orchestration", "worker-release"]:
            did = cmd[cmd.index("--dispatch") + 1]
            if state["release_settled"].get(did, True):
                return sp.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {"ok": True, "result": {"dispatchId": did, "state": "released", "processAction": "closed_agent_terminal"}}
                    ),
                    stderr="",
                )
            return sp.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps({"ok": False, "error": {"code": "dispatch_not_settled", "message": "still active"}}),
                stderr="",
            )
        if sub == ["orchestration", "worker-stop"]:
            did = cmd[cmd.index("--dispatch") + 1]
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {"ok": True, "result": {"dispatchId": did, "state": "stopped", "processAction": "closed_agent_terminal"}}
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    # 1. 第 1 单：无存活协调器时自动创建 1 个协调器终端 + Run，并以 spec-file 启动受管 Worker
    d1 = dispatch_remake_agent_analysis(j1)
    assert d1["status"] == "analyzing"
    assert d1["agent_session_id"] == "ctx_w_01"
    assert "受管 Worker" in d1["progress_text"]
    prompt_1 = (remake_job_dir(j1) / "agent_prompt.md").read_text(encoding="utf-8")
    assert "worker_done" in prompt_1
    dispatch_1 = json.loads((remake_job_dir(j1) / "agent_dispatch.json").read_text(encoding="utf-8"))
    assert dispatch_1["dispatch_mode"] == "worker"
    assert dispatch_1["dispatch_id"] == "ctx_w_01"
    assert dispatch_1["task_id"] == "task_w_01"
    assert dispatch_1["run_id"] == "run_remake_01"
    assert dispatch_1["coordinator_handle"] == "term_coord_01"
    assert dispatch_1["terminal"] == "structworker_01"
    assert dispatch_1["worker_model"] == "gemini-helium"
    assert dispatch_1["worker_effort"] == "medium"
    assert state["coord_seq"] == 1

    # 2. 第 2 单：复用已存活协调器终端与 Run，绝不重复创建终端
    d2 = dispatch_remake_agent_analysis(j2)
    assert d2["agent_session_id"] == "ctx_w_02"
    assert state["coord_seq"] == 1
    assert state["run_seq"] == 1

    # 3. 第 3 单：模拟协调器刚被外部关闭，worker-start 自动重建协调器并重试成功
    state["fail_first_start_stale"] = True
    d3 = dispatch_remake_agent_analysis(j3)
    assert d3["agent_session_id"] == "ctx_w_03"
    assert state["coord_seq"] == 2
    assert state["run_seq"] == 2

    # 4. 完单回收：j1 已 settled -> worker-release 秒关并标 closed:ctx_w_01（幂等）
    update_remake_job(j1, status="queued_render")
    assert cleanup_finished_agent_terminals(worker_force_stop_sec=20.0) == 1
    assert get_remake_job(j1)["agent_session_id"] == "closed:ctx_w_01"
    assert cleanup_finished_agent_terminals(worker_force_stop_sec=20.0) == 0

    # 5. 完单但忘记发 worker_done：j2 宽限期内只试 worker-release 不强杀，满宽限期自动 worker-stop 兜底关窗
    update_remake_job(j2, status="queued_render")
    assert cleanup_finished_agent_terminals(worker_force_stop_sec=60.0) == 0
    assert get_remake_job(j2)["agent_session_id"] == "ctx_w_02"
    assert cleanup_finished_agent_terminals(worker_force_stop_sec=0.0) == 1
    assert get_remake_job(j2)["agent_session_id"] == "closed:ctx_w_02"
    stop_calls = [c for c in calls if c[1:3] == ["orchestration", "worker-stop"]]
    assert len(stop_calls) == 1 and "ctx_w_02" in stop_calls[0]


def test_managed_worker_fast_check_quota_timeout_and_external_release(monkeypatch, tmp_path):
    """验证受管 Worker 快检（运行中/额度耗尽/异常退出）、超时秒关以及外部 CLI 释放不自杀保护。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import (
        _connect,
        create_remake_job,
        fail_stale_analyzing_jobs,
        get_remake_job,
        remake_job_dir,
        update_remake_job,
    )
    from drama_studio.remake_worker import check_analyzing_jobs_fast, cleanup_finished_agent_terminals

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")

    ref_mp4 = tmp_path / "ref_w2.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_w2.png"
    Image.new("RGB", (64, 64), (100, 180, 90)).save(prod_png)

    j_live = create_remake_job(ref_mp4, prod_png, title="运行中Worker", submitter="测试", mode="swap")["job_id"]
    j_quota = create_remake_job(ref_mp4, prod_png, title="额度耗尽Worker", submitter="测试", mode="swap")["job_id"]
    j_timeout = create_remake_job(ref_mp4, prod_png, title="超时Worker", submitter="测试", mode="swap")["job_id"]
    j_ext = create_remake_job(ref_mp4, prod_png, title="外部提交Worker", submitter="测试", mode="swap")["job_id"]

    update_remake_job(j_live, status="analyzing", agent_session_id="ctx_live_01")
    update_remake_job(j_quota, status="analyzing", agent_session_id="ctx_quota_02")
    update_remake_job(j_timeout, status="analyzing", agent_session_id="ctx_timeout_03")
    update_remake_job(j_ext, status="queued_render", agent_session_id="ctx_ext_04")
    (remake_job_dir(j_ext) / "agent_dispatch.json").write_text(
        json.dumps({"dispatch_id": "ctx_ext_04", "terminal": "structworker_ext_04"}),
        encoding="utf-8",
    )

    stopped_or_released: list[tuple[str, str]] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        sub = cmd[1:3]
        did = cmd[cmd.index("--dispatch") + 1]
        if sub == ["orchestration", "worker-show"]:
            if did == "ctx_live_01":
                payload = {
                    "ok": True,
                    "result": {
                        "dispatchId": did,
                        "state": "ready",
                        "stage": "input_accepted",
                        "liveness": "live",
                        "activity": "working",
                        "terminalState": "active",
                    },
                }
            elif did == "ctx_quota_02":
                payload = {
                    "ok": True,
                    "result": {
                        "dispatchId": did,
                        "state": "ready",
                        "stage": "input_accepted",
                        "liveness": "live",
                        "activity": "idle",
                        "terminalState": "active",
                    },
                }
            else:
                payload = {"ok": True, "result": {"dispatchId": did, "state": "ready", "terminalState": "active"}}
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if sub == ["orchestration", "worker-read"]:
            payload = {
                "ok": True,
                "result": {
                    "dispatchId": did,
                    "source": "transcript",
                    "transcript": {
                        "messages": [
                            {
                                "role": "assistant",
                                "blocks": [{"type": "text", "text": "HTTP 429 quota exceeded: usage limit reached"}],
                            }
                        ]
                    },
                },
            }
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if sub == ["orchestration", "worker-release"]:
            stopped_or_released.append(("release", did))
            return sp.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps({"ok": False, "error": {"code": "dispatch_not_settled", "message": "not settled"}}),
                stderr="",
            )
        if sub == ["orchestration", "worker-stop"]:
            stopped_or_released.append(("stop", did))
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"dispatchId": did, "state": "stopped"}}),
                stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    # 1. 快检：ctx_live_01 保持 analyzing；ctx_quota_02 命中 transcript 额度错误立刻失败并 worker-stop 关窗
    assert check_analyzing_jobs_fast(grace_sec=0.0, terminal_hits={}) == 1
    assert get_remake_job(j_live)["status"] == "analyzing"
    q_row = get_remake_job(j_quota)
    assert q_row["status"] == "failed"
    assert "额度不足" in q_row["error_text"]
    assert q_row["agent_session_id"] == "closed:ctx_quota_02"
    assert ("stop", "ctx_quota_02") in stopped_or_released

    # 2. 超时失败：fail_stale_analyzing_jobs 后 cleanup_finished_agent_terminals 立刻强关（不等宽限期）
    with _connect() as conn:
        conn.execute(
            "UPDATE remake_jobs SET updated_at = '2020-01-01T00:00:00+00:00' WHERE job_id = ?",
            (j_timeout,),
        )
        conn.commit()
    assert fail_stale_analyzing_jobs(60) == 1
    assert cleanup_finished_agent_terminals(worker_force_stop_sec=999.0) == 1
    assert get_remake_job(j_timeout)["agent_session_id"] == "closed:ctx_timeout_03"
    assert ("stop", "ctx_timeout_03") in stopped_or_released

    # 3. 外部 CLI 释放护栏：Worker 本人进程执行时不自杀，外部进程执行时立刻释放关窗
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "structworker_ext_04")
    assert remake_agent.release_worker_for_job_if_external(j_ext) is False
    assert get_remake_job(j_ext)["agent_session_id"] == "ctx_ext_04"

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    assert remake_agent.release_worker_for_job_if_external(j_ext) is True
    assert get_remake_job(j_ext)["agent_session_id"] == "closed:ctx_ext_04"
    assert ("stop", "ctx_ext_04") in stopped_or_released


def test_managed_worker_model_and_effort_config_variants(monkeypatch, tmp_path):
    """验证 REMAKE_AGENT_WORKER_MODEL / EFFORT 默认值、自定义值及留空回退行为。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job, remake_job_dir

    # 默认配置检查（未在环境变量覆盖时应为 gemini-helium + medium）
    assert ds_config.REMAKE_AGENT_WORKER_MODEL == "gemini-helium"
    assert ds_config.REMAKE_AGENT_WORKER_EFFORT == "medium"

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "worker")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_coord_fixed")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_fixed")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    remake_agent.reset_worker_start_cooldown()

    ref_mp4 = tmp_path / "ref_m.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_m.png"
    Image.new("RGB", (64, 64), (80, 120, 200)).save(prod_png)

    captured_cmds: list[list[str]] = []
    seq = {"n": 0}

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        captured_cmds.append(list(cmd))
        seq["n"] += 1
        return sp.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "result": {
                        "dispatchId": f"ctx_m_{seq['n']:02d}",
                        "taskId": f"task_m_{seq['n']:02d}",
                        "runId": "run_fixed",
                        "state": "ready",
                        "mode": "structured",
                        "terminal": f"structworker_m_{seq['n']:02d}",
                        "workspace": "wt::tk-remake",
                    },
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    def _run_case(cfg_model: str, cfg_effort: str, title: str):
        monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_MODEL", cfg_model)
        monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_EFFORT", cfg_effort)
        jid = create_remake_job(ref_mp4, prod_png, title=title, submitter="测试", mode="swap")["job_id"]
        preprocess_remake_job(jid)
        captured_cmds.clear()
        rec = remake_agent.trigger_orca_agent_for_job(jid)
        disk = json.loads((remake_job_dir(jid) / "agent_dispatch.json").read_text(encoding="utf-8"))
        assert len(captured_cmds) == 1
        return captured_cmds[0], rec, disk

    # 1. 默认：gemini-helium + medium
    cmd1, rec1, disk1 = _run_case("gemini-helium", "medium", "默认模型档位")
    assert "--model" in cmd1 and cmd1[cmd1.index("--model") + 1] == "gemini-helium"
    assert "--effort" in cmd1 and cmd1[cmd1.index("--effort") + 1] == "medium"
    assert rec1["worker_model"] == "gemini-helium" and rec1["worker_effort"] == "medium"
    assert disk1["worker_model"] == "gemini-helium" and disk1["worker_effort"] == "medium"

    # 2. 自定义模型 + 档位
    cmd2, rec2, disk2 = _run_case("claude-sonnet-5-5", "low", "自定义模型档位")
    assert "--model" in cmd2 and cmd2[cmd2.index("--model") + 1] == "claude-sonnet-5-5"
    assert "--effort" in cmd2 and cmd2[cmd2.index("--effort") + 1] == "low"
    assert rec2["worker_model"] == "claude-sonnet-5-5" and rec2["worker_effort"] == "low"
    assert disk2["worker_model"] == "claude-sonnet-5-5" and disk2["worker_effort"] == "low"

    # 3. 仅指定模型、档位留空 -> 仅传 --model，不传 --effort
    cmd3, rec3, disk3 = _run_case("gemini-4-carbon", "", "仅自定义模型")
    assert "--model" in cmd3 and cmd3[cmd3.index("--model") + 1] == "gemini-4-carbon"
    assert "--effort" not in cmd3
    assert rec3["worker_model"] == "gemini-4-carbon" and rec3["worker_effort"] == ""
    assert disk3["worker_model"] == "gemini-4-carbon" and disk3["worker_effort"] == ""

    # 4. 模型留空（即使档位非空或同为空）-> 回退 Orca 默认，不传 --model 与 --effort
    cmd4, rec4, disk4 = _run_case("", "medium", "留空回退默认")
    assert "--model" not in cmd4 and "--effort" not in cmd4
    assert rec4["worker_model"] == "" and rec4["worker_effort"] == ""
    assert disk4["worker_model"] == "" and disk4["worker_effort"] == ""

    cmd5, rec5, disk5 = _run_case("", "", "全留空回退默认")
    assert "--model" not in cmd5 and "--effort" not in cmd5
    assert rec5["worker_model"] == "" and rec5["worker_effort"] == ""
    assert disk5["worker_model"] == "" and disk5["worker_effort"] == ""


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


def test_feedback_qa_lifecycle_and_role_isolation(monkeypatch, tmp_path):
    """验证问题反馈全链路：员工隔离提交 -> 自动生成成片对比拼图取证包 -> 专属质检受管 Worker 派单 -> 回写诊断报告 -> 自动关窗 -> 角色视图分层与统计。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent, remake_qa
    from drama_studio.remake_store import (
        get_remake_feedback,
        save_feedback_diagnosis,
        update_remake_job,
    )
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_QA_AGENT_ENABLED", True)
    monkeypatch.setattr(ds_config, "REMAKE_QA_WORKER_MODEL", "gemini-helium")
    monkeypatch.setattr(ds_config, "REMAKE_QA_WORKER_EFFORT", "medium")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_qa_coord")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_qa_fixed")
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    monkeypatch.setattr(remake_qa, "resolve_orca_bin", lambda: "orca.exe")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    ref_mp4 = tmp_path / "ref_fb.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_fb.png"
    Image.new("RGB", (128, 128), (220, 60, 60)).save(prod_png)
    gen_shot = tmp_path / "gen_s01.mp4"
    _make_demo_clip(gen_shot, "#15803d", 360, 640, 2.0, 12)

    orca_calls: list[list[str]] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        orca_calls.append(list(cmd))
        if cmd[1:3] == ["orchestration", "worker-start"]:
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_qa_test_01",
                            "taskId": "task_qa_01",
                            "runId": "run_qa_fixed",
                            "state": "ready",
                            "mode": "structured",
                            "terminal": "structworker_qa_01",
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["orchestration", "worker-release"]:
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"outcome": "released"}}),
                stderr="",
            )
        return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {}}), stderr="")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)
    monkeypatch.setattr(remake_qa, "_run_orca_cli", fake_orca)

    try:
        with TestClient(app) as admin_client, TestClient(app) as emp_client, TestClient(app) as emp2_client:
            # 1. 注册管理员与两名普通员工
            _register_and_login(admin_client, "qa_admin", "pass1234", "管理员")
            _register_and_login(emp_client, "qa_emp1", "pass1234", "员工甲")
            _register_and_login(emp2_client, "qa_emp2", "pass1234", "员工乙")

            # 2. 员工甲提交一个作品并模拟已完成（附 generated_shots/S01.mp4）
            with ref_mp4.open("rb") as vf, prod_png.open("rb") as pf:
                r_job = emp_client.post(
                    "/api/remake/jobs",
                    files={
                        "reference_video": ("ref_fb.mp4", vf, "video/mp4"),
                        "product_image": ("prod_fb.png", pf, "image/png"),
                    },
                    data={"mode": "remix", "note": "换成公园草坪、再换成大海、再换迷你博美、画面加中文字幕"},
                )
            assert r_job.status_code == 200
            jid = r_job.json()["job_id"]
            preprocess_remake_job(jid)
            root = remake_job_dir(jid)
            (root / "generated_shots" / "S01.mp4").write_bytes(gen_shot.read_bytes())
            update_remake_job(jid, status="done", output_clean_rel="generated_shots/S01.mp4")

            # 3. 员工乙无权反馈员工甲的作品（403）
            r_forbid = emp2_client.post(
                "/api/remake/feedbacks",
                json={"job_id": jid, "issue_tags": ["产品忽大忽小 / 比例失真"], "user_description": "越权测试"},
            )
            assert r_forbid.status_code == 403

            # 4. 员工甲正常提交反馈
            r_fb = emp_client.post(
                "/api/remake/feedbacks",
                json={
                    "job_id": jid,
                    "issue_tags": ["产品忽大忽小 / 比例失真", "宠物/背景不统一或未按备注换"],
                    "affected_shots": "S01",
                    "user_description": "球一会儿变大一会儿变小，背景也没统一",
                },
            )
            assert r_fb.status_code == 200, r_fb.text
            fid = r_fb.json()["feedback_id"]
            assert r_fb.json()["status"] == "queued_qa"

            # 5. 后台派发成片质检员 -> 自动生成 output_contact_sheet.jpg + qa_brief.md + qa_prompt.md + worker-start
            dispatched = remake_qa.dispatch_next_queued_feedback()
            assert dispatched is not None
            assert dispatched["status"] == "investigating"
            assert dispatched["qa_session_id"] == "ctx_qa_test_01"
            assert (root / "feedback" / fid / "output_contact_sheet.jpg").exists()
            assert (root / "feedback" / fid / "qa_brief.md").exists()
            prompt_txt = (root / "feedback" / fid / "qa_prompt.md").read_text(encoding="utf-8")
            assert "user_note_overload" in prompt_txt and "remake-feedback-report" in prompt_txt
            start_cmds = [c for c in orca_calls if c[1:3] == ["orchestration", "worker-start"]]
            assert len(start_cmds) == 1
            assert "gemini-helium" in start_cmds[0] and "medium" in start_cmds[0]

            # 6. 质检员回写诊断报告 -> 自动标记 resolved，后台自动 release 关窗
            saved = save_feedback_diagnosis(
                fid,
                category="user_note_overload",
                is_user_prompt_issue=True,
                summary="提单备注同时写了公园和大海两个冲突背景，且要求跨体型换迷你博美，导致模型比例与场景漂移。",
                evidence="note 共 26 字含冲突场景与画中加字禁区；plan.json S01 已按备注尝试融合导致画面失衡。",
                advice="下次备注只保留 1 个核心背景（如仅写「公园草坪」），宠物与原片体型保持一致，不要要求画中加中文字幕。",
                confidence="high",
            )
            assert saved["status"] == "resolved"
            assert saved["is_user_prompt_issue"] is True
            assert saved["needs_code_fix"] is False

            closed_n = remake_qa.cleanup_finished_qa_sessions(min_age_sec=0)
            assert closed_n == 1
            assert get_remake_feedback(fid)["qa_session_id"] == "closed:ctx_qa_test_01"

            # 7. 验证角色视图分层（选项 2A）：普通员工不暴露原始 evidence_detail / qa_session_id；管理员完整可见 + 统计准确
            r_emp_list = emp_client.get("/api/remake/feedbacks")
            assert r_emp_list.status_code == 200
            emp_items = r_emp_list.json()["items"]
            assert len(emp_items) == 1
            assert emp_items[0]["diagnosis_summary"]
            assert emp_items[0]["actionable_advice"]
            assert emp_items[0]["evidence_detail"] == ""
            assert emp_items[0]["qa_session_id"] == ""

            r_emp2_list = emp2_client.get("/api/remake/feedbacks")
            assert r_emp2_list.status_code == 200 and len(r_emp2_list.json()["items"]) == 0

            r_adm_list = admin_client.get("/api/remake/feedbacks?category=user_note_overload")
            assert r_adm_list.status_code == 200
            adm_data = r_adm_list.json()
            assert len(adm_data["items"]) == 1
            assert "plan.json S01" in adm_data["items"][0]["evidence_detail"]
            assert adm_data["stats"]["by_category"]["user_note_overload"] == 1
            assert adm_data["stats"]["user_prompt_issue_count"] == 1
            assert adm_data["stats"]["fixed_count"] == 0

            # 8. 验证「标记已修复」权限隔离、角色展示、统计与筛选
            r_emp_fix = emp_client.post(
                f"/api/remake/feedbacks/{fid}/fix",
                json={"is_fixed": True, "fix_summary": "越权尝试"},
            )
            assert r_emp_fix.status_code == 403

            r_adm_fix = admin_client.post(
                f"/api/remake/feedbacks/{fid}/fix",
                json={
                    "is_fixed": True,
                    "fix_summary": "已上线小件尺寸留白归一化与空镜 v2v 路由修复",
                    "fix_commit": "319a878",
                },
            )
            assert r_adm_fix.status_code == 200
            fixed_adm = r_adm_fix.json()
            assert fixed_adm["is_fixed"] is True
            assert fixed_adm["fix_commit"] == "319a878"
            assert fixed_adm["fixed_at"]

            # 员工侧也能看到「系统已修复」和通俗修复说明，但不暴露 git commit
            r_emp_after = emp_client.get("/api/remake/feedbacks")
            assert r_emp_after.status_code == 200
            emp_fb = r_emp_after.json()["items"][0]
            assert emp_fb["is_fixed"] is True
            assert "留白归一化" in emp_fb["fix_summary"]
            assert emp_fb["fix_commit"] == ""

            # 管理员按 is_fixed 筛选与统计校验
            r_fixed_only = admin_client.get("/api/remake/feedbacks?is_fixed=true")
            assert r_fixed_only.status_code == 200
            assert len(r_fixed_only.json()["items"]) == 1
            assert r_fixed_only.json()["stats"]["fixed_count"] == 1

            r_unfixed_only = admin_client.get("/api/remake/feedbacks?is_fixed=false")
            assert r_unfixed_only.status_code == 200
            assert len(r_unfixed_only.json()["items"]) == 0

            # 管理员可撤销已修复标记
            r_unfix = admin_client.post(
                f"/api/remake/feedbacks/{fid}/fix",
                json={"is_fixed": False},
            )
            assert r_unfix.status_code == 200
            assert r_unfix.json()["is_fixed"] is False
            assert r_unfix.json()["fix_summary"] == ""
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]




def test_managed_worker_start_self_heal_release_and_retry_success(monkeypatch, tmp_path):
    """验证 worker-start 报 lost track of its models / start_failed 并带残余 dispatchId 时，自动释放红点窗并退避重试成功。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "worker")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_coord_heal")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_heal")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_RETRIES", 2)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_RETRY_DELAY_SEC", 4.0)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    remake_agent.reset_worker_start_cooldown()

    ref_mp4 = tmp_path / "ref_heal.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_heal.png"
    Image.new("RGB", (64, 64), (70, 140, 210)).save(prod_png)
    jid = create_remake_job(ref_mp4, prod_png, title="自愈重试单", submitter="测试", mode="swap")["job_id"]
    preprocess_remake_job(jid)

    sleeps: list[float] = []
    monkeypatch.setattr(remake_agent.time, "sleep", lambda sec: sleeps.append(float(sec)))

    attempts = {"start": 0}
    released: list[tuple[str, str]] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        sub = cmd[1:3]
        if sub == ["orchestration", "worker-start"]:
            attempts["start"] += 1
            if attempts["start"] == 1:
                # 第 1 次：JSON residualResources + lost track of its models
                return sp.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "start_failed",
                                "message": "Antigravity lost track of its models. Send your message again to restart it.",
                                "residualResources": {"dispatchId": "ctx_residual_01"},
                            },
                        }
                    ),
                    stderr="",
                )
            if attempts["start"] == 2:
                # 第 2 次：纯文本中带 dispatchId=ctx_residual_02 + Antigravity couldn't start
                return sp.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="start_failed: Antigravity couldn't start. Send your message to try again. dispatchId=ctx_residual_02",
                )
            # 第 3 次：成功
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_ok_03",
                            "taskId": "task_ok_03",
                            "runId": "run_heal",
                            "state": "ready",
                            "mode": "structured",
                            "terminal": "structworker_ok_03",
                            "workspace": "wt::tk-remake",
                        },
                    }
                ),
                stderr="",
            )
        if sub == ["orchestration", "worker-release"]:
            did = cmd[cmd.index("--dispatch") + 1]
            released.append(("release", did))
            if did == "ctx_residual_02":
                # 模拟第 2 个残余窗 release 报未 settled，验证自动兜底 worker-stop
                return sp.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps({"ok": False, "error": {"code": "dispatch_not_settled", "message": "busy"}}),
                    stderr="",
                )
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"dispatchId": did, "state": "released"}}),
                stderr="",
            )
        if sub == ["orchestration", "worker-stop"]:
            did = cmd[cmd.index("--dispatch") + 1]
            released.append(("stop", did))
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"dispatchId": did, "state": "stopped"}}),
                stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    rec = remake_agent.trigger_orca_agent_for_job(jid)
    assert rec["dispatch_id"] == "ctx_ok_03"
    assert attempts["start"] == 3
    assert sleeps == [4.0, 8.0]
    assert released == [
        ("release", "ctx_residual_01"),
        ("release", "ctx_residual_02"),
        ("stop", "ctx_residual_02"),
    ]


def test_managed_worker_start_retries_exhausted_releases_all_residuals(monkeypatch, tmp_path):
    """验证瞬态启动失败重试耗尽时每次残余 dispatchId 均被释放且报错清晰，且明确额度错误不盲目重试。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "worker")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_coord_exhaust")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_exhaust")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_RETRIES", 2)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_RETRY_DELAY_SEC", 4.0)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    remake_agent.reset_worker_start_cooldown()

    ref_mp4 = tmp_path / "ref_ex.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_ex.png"
    Image.new("RGB", (64, 64), (160, 80, 90)).save(prod_png)
    jid = create_remake_job(ref_mp4, prod_png, title="重试耗尽单", submitter="测试", mode="swap")["job_id"]
    preprocess_remake_job(jid)

    sleeps: list[float] = []
    monkeypatch.setattr(remake_agent.time, "sleep", lambda sec: sleeps.append(float(sec)))

    state = {"n": 0, "quota_mode": False}
    released: list[str] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        sub = cmd[1:3]
        if sub == ["orchestration", "worker-start"]:
            state["n"] += 1
            did = f"ctx_fail_{state['n']:02d}"
            if state["quota_mode"]:
                return sp.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "start_failed",
                                "message": f"HTTP 429 quota exceeded dispatchId={did}",
                            },
                        }
                    ),
                    stderr="",
                )
            return sp.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "dispatch_input",
                            "message": f"Antigravity lost track of its models (dispatchId={did})",
                        },
                    }
                ),
                stderr="",
            )
        if sub == ["orchestration", "worker-release"]:
            did = cmd[cmd.index("--dispatch") + 1]
            released.append(did)
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "result": {"dispatchId": did, "state": "released"}}),
                stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    # 1. 瞬态失败连败 3 次：每次残余窗口全部释放，退避 4s / 8s，报错包含重试次数与释放计数
    with pytest.raises(remake_agent.RemakeAgentError) as exc_info:
        remake_agent.trigger_orca_agent_for_job(jid)
    msg = str(exc_info.value)
    assert "已重试 2 次，共 3 次尝试" in msg
    assert "已释放 3 个残余窗口" in msg
    assert "lost track of its models" in msg
    assert state["n"] == 3
    assert sleeps == [4.0, 8.0]
    assert released == ["ctx_fail_01", "ctx_fail_02", "ctx_fail_03"]

    # 2. 明确 quota 429 错误：仍释放残余窗，但不做无意义短退避重试
    state["n"] = 0
    state["quota_mode"] = True
    sleeps.clear()
    released.clear()
    with pytest.raises(remake_agent.RemakeAgentError) as q_exc:
        remake_agent.trigger_orca_agent_for_job(jid)
    assert "429" in str(q_exc.value)
    assert state["n"] == 1
    assert sleeps == []
    assert released == ["ctx_fail_01"]


def test_managed_worker_cooldown_and_max_concurrent_limit(monkeypatch, tmp_path):
    """验证受管 Worker 启动错峰冷却（默认 4s）与第 2 阶段并发上限（默认 1，可调大至 2）生效。"""
    import subprocess as sp

    from drama_studio import config as ds_config
    from drama_studio import remake_agent
    from drama_studio.remake_store import create_remake_job, get_remake_job
    from drama_studio.remake_worker import dispatch_next_waiting_analysis_job

    # 校验默认配置符合预期
    assert ds_config.REMAKE_AGENT_WORKER_MAX_CONCURRENT == 1
    assert ds_config.REMAKE_AGENT_WORKER_START_COOLDOWN_SEC == 4.0
    assert ds_config.REMAKE_AGENT_WORKER_START_RETRIES == 2
    assert ds_config.REMAKE_AGENT_WORKER_RETRY_DELAY_SEC == 4.0

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AUTO_AGENT_ENABLED", True)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_DISPATCH_MODE", "worker")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_coord_conc")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_conc")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 4.0)
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_MAX_CONCURRENT", 1)
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    remake_agent.reset_worker_start_cooldown()

    ref_mp4 = tmp_path / "ref_conc.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_conc.png"
    Image.new("RGB", (64, 64), (40, 180, 120)).save(prod_png)

    j1 = create_remake_job(ref_mp4, prod_png, title="并发单1", submitter="测试", mode="swap")["job_id"]
    j2 = create_remake_job(ref_mp4, prod_png, title="并发单2", submitter="测试", mode="swap")["job_id"]
    j3 = create_remake_job(ref_mp4, prod_png, title="并发单3", submitter="测试", mode="swap")["job_id"]
    for jid in (j1, j2, j3):
        preprocess_remake_job(jid)

    clock = {"t": 100.0}
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock["t"]

    def fake_sleep(sec: float) -> None:
        sleeps.append(round(float(sec), 3))
        clock["t"] += float(sec)

    monkeypatch.setattr(remake_agent.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(remake_agent.time, "sleep", fake_sleep)

    seq = {"n": 0}
    start_times: list[float] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        assert cmd[1:3] == ["orchestration", "worker-start"]
        seq["n"] += 1
        start_times.append(clock["t"])
        return sp.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "result": {
                        "dispatchId": f"ctx_conc_{seq['n']:02d}",
                        "taskId": f"task_conc_{seq['n']:02d}",
                        "runId": "run_conc",
                        "state": "ready",
                        "mode": "structured",
                        "terminal": f"structworker_conc_{seq['n']:02d}",
                        "workspace": "wt::tk-remake",
                    },
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)

    # 1. 默认上限为 1：第 1 单成功派发，第 2 次调度被并发上限拦住
    r1 = dispatch_next_waiting_analysis_job()
    assert r1 is not None and r1["job_id"] == j1 and r1["status"] == "analyzing"
    assert dispatch_next_waiting_analysis_job() is None
    assert get_remake_job(j2)["status"] == "waiting_analysis"
    assert sleeps == []

    # 2. 将并发上限调至 2，且时间仅过了 1.2s：第 2 单放行并补足剩余 2.8s 冷却，第 3 单仍被上限 2 拦住
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_MAX_CONCURRENT", 2)
    clock["t"] += 1.2
    r2 = dispatch_next_waiting_analysis_job()
    assert r2 is not None and r2["job_id"] == j2 and r2["status"] == "analyzing"
    assert sleeps == [2.8]
    assert round(start_times[1] - start_times[0], 3) == 4.0

    # 已达并发上限 2，第 3 单继续排队
    assert dispatch_next_waiting_analysis_job() is None
    assert get_remake_job(j3)["status"] == "waiting_analysis"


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


def test_autofix_bot_schedule_dirty_guard_and_admin_api(tmp_path: Path, monkeypatch) -> None:
    """验证自动修复运维员：每日定时巡检、脏工作区安全跳过、gemini-4-carbon high 派单、完单关窗、空闲重启门禁与管理员 API。"""
    import subprocess as sp
    from datetime import datetime
    from PIL import Image

    from drama_studio import config as ds_config
    from drama_studio import remake_agent, remake_autofix
    from drama_studio.remake_store import (
        create_remake_feedback,
        create_remake_job,
        finish_autofix_run,
        get_autofix_run,
        list_autofix_runs,
        save_feedback_diagnosis,
        set_remake_meta,
        update_remake_job,
    )
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AUTOFIX_ENABLED", True)
    monkeypatch.setattr(ds_config, "REMAKE_AUTOFIX_WORKER_MODEL", "gemini-4-carbon")
    monkeypatch.setattr(ds_config, "REMAKE_AUTOFIX_WORKER_EFFORT", "high")
    monkeypatch.setattr(ds_config, "REMAKE_AUTOFIX_SCHEDULE_TIME", "02:30")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_COORDINATOR_HANDLE", "term_af_coord")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_RUN_ID", "run_af_coord")
    monkeypatch.setattr(ds_config, "REMAKE_AGENT_WORKER_START_COOLDOWN_SEC", 0.0)
    monkeypatch.setattr(remake_agent, "resolve_orca_bin", lambda: "orca.exe")
    monkeypatch.setattr(remake_autofix, "resolve_orca_bin", lambda: "orca.exe")

    ref_mp4 = tmp_path / "ref_af.mp4"
    _make_two_scene_reference_video(ref_mp4)
    prod_png = tmp_path / "prod_af.png"
    Image.new("RGB", (64, 64), (80, 120, 220)).save(prod_png)
    job = create_remake_job(ref_mp4, prod_png, title="自动修复测试单", submitter="员工甲", mode="remix")
    jid = job["job_id"]
    update_remake_job(jid, status="done")

    fb = create_remake_feedback(
        jid,
        owner_user_id="u_emp",
        submitter="员工甲",
        issue_tags=["产品忽大忽小 / 比例失真"],
        user_description="远景产品偏大",
    )
    fid = fb["feedback_id"]
    save_feedback_diagnosis(
        fid,
        category="agent_plan_bug",
        is_user_prompt_issue=False,
        summary="接单提示词漏写紧凑尺寸约束。",
        evidence="plan.json S02 写了 clearly visible LED ring。",
        advice="待系统优化接单提示词。",
        needs_code_fix=True,
    )

    orca_calls: list[list[str]] = []

    def fake_orca(cmd: list[str], timeout_sec: float = 15.0):
        orca_calls.append(list(cmd))
        if cmd[1:3] == ["orchestration", "worker-start"]:
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_af_01",
                            "taskId": "task_af_01",
                            "runId": "run_af_coord",
                            "state": "ready",
                            "mode": "structured",
                            "terminal": "structworker_af_01",
                        },
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["orchestration", "worker-release"]:
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {"outcome": "released"}}), stderr="")
        return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "result": {}}), stderr="")

    monkeypatch.setattr(remake_agent, "_run_orca_cli", fake_orca)
    monkeypatch.setattr(remake_autofix, "_run_orca_cli", fake_orca)

    # 1. 未到定时时间（02:15）不触发
    monkeypatch.setattr(remake_autofix, "get_git_dirty_files", lambda repo_root=None: [])
    assert remake_autofix.maybe_run_scheduled_autofix(now_local=datetime(2026, 12, 25, 2, 15)) is None
    assert orca_calls == []

    # 2. 到点（02:35）但仓库存在未提交改动 -> 自动跳过并记录 skipped，不唤起 Worker
    monkeypatch.setattr(remake_autofix, "get_git_dirty_files", lambda repo_root=None: ["drama_studio/web/app.py"])
    assert remake_autofix.maybe_run_scheduled_autofix(now_local=datetime(2026, 12, 25, 2, 35)) is None
    assert orca_calls == []
    runs = list_autofix_runs(limit=5)
    assert len(runs) == 1 and runs[0]["status"] == "skipped"

    # 3. 清理工作区并模拟次日 02:30 -> 派发 gemini-4-carbon high 受管 Worker，且当日绝不重复触发
    monkeypatch.setattr(remake_autofix, "get_git_dirty_files", lambda repo_root=None: [])
    run = remake_autofix.maybe_run_scheduled_autofix(now_local=datetime(2026, 12, 26, 2, 30))
    assert run is not None and run["status"] == "running"
    assert run["session_id"] == "ctx_af_01"
    assert run["target_feedback_ids"] == [fid]
    start_cmds = [c for c in orca_calls if c[1:3] == ["orchestration", "worker-start"]]
    assert len(start_cmds) == 1
    assert "gemini-4-carbon" in start_cmds[0] and "high" in start_cmds[0]

    # 同日再次调用（即使 03:00）也不重复触发
    assert remake_autofix.maybe_run_scheduled_autofix(now_local=datetime(2026, 12, 26, 3, 0)) is None

    # 验证简报与指令文件已生成
    run_dir = ds_config.REMAKE_JOBS_DIR / "autofix_runs" / run["run_id"]
    assert (run_dir / "autofix_brief.md").exists()
    prompt_txt = (run_dir / "autofix_prompt.md").read_text(encoding="utf-8")
    assert fid in prompt_txt and "remake-feedback-fix" in prompt_txt and "remake-safe-restart" in prompt_txt

    # 4. 批次完成回写后自动释放关窗
    finish_autofix_run(
        run["run_id"],
        status="succeeded",
        commit_sha="abc1234",
        fixed_feedback_ids=[fid],
        summary="已修复并全量测试通过",
    )
    assert remake_autofix.cleanup_finished_autofix_sessions(min_age_sec=0) == 1
    assert get_autofix_run(run["run_id"])["session_id"] == "closed:ctx_af_01"

    # 5. 安全重启门禁：存在 generating 任务时拒绝重启
    update_remake_job(jid, status="generating")
    res_busy = remake_autofix.safe_restart_workbench(wait_sec=0.0)
    assert res_busy["restarted"] is False
    assert res_busy["busy"]["active_jobs"] == 1
    update_remake_job(jid, status="done")

    # 6. 管理员 API 鉴权与手动派发验证
    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    try:
        with TestClient(app) as admin_client, TestClient(app) as emp_client:
            _register_and_login(admin_client, "af_admin", "pass1234", "管理员")
            _register_and_login(emp_client, "af_emp", "pass1234", "员工")

            assert emp_client.get("/api/remake/autofix/status").status_code == 403
            assert emp_client.post("/api/remake/autofix/run").status_code == 403

            r_st = admin_client.get("/api/remake/autofix/status")
            assert r_st.status_code == 200
            st_data = r_st.json()
            assert st_data["worker_model"] == "gemini-4-carbon"
            assert st_data["worker_effort"] == "high"
            assert st_data["schedule_time"] == "02:30"
            assert st_data["pending_count"] == 1

            set_remake_meta("autofix_last_scheduled_date", "")
            r_run = admin_client.post("/api/remake/autofix/run")
            assert r_run.status_code == 200
            assert r_run.json()["started"] is True
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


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


def test_image_studio_planner_ego_runner_and_api_lifecycle(tmp_path: Path, monkeypatch) -> None:
    """验证产品生图工坊：5大电商套图提示词规划、Ego Lite 运行进度同步、角色隔离、单张重抽、ZIP打包与存入产品库。"""
    import io
    import zipfile
    from PIL import Image

    from drama_studio import config as ds_config
    from drama_studio import image_studio
    from drama_studio.remake_store import create_product, list_products
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "IMAGE_STUDIO_DIR", tmp_path / "image_studio_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(image_studio, "resolve_ego_browser_bin", lambda: "ego-browser.exe")

    # 1. 验证 5 大类套图规划（主图 + 介绍 + 尺寸 + 2场景 + 2SKU = 7 张）与 3 种语言提示词
    items_en = image_studio.build_ecommerce_image_plan(
        product_name="宠物智能弹力球",
        size_spec="直径 5.5cm",
        selling_points="自动滚动, 防咬硅胶, Type-C快充",
        sku_specs="蓝色单只装, 粉色单只装",
        categories=["main", "intro", "dimensions", "scenarios", "sku"],
        target_language="en",
        aspect_ratio="auto",
        resolution="2K",
    )
    assert len(items_en) == 7
    assert [it["category"] for it in items_en] == ["main", "intro", "dimensions", "scenarios", "scenarios", "sku", "sku"]
    assert items_en[0]["aspect_ratio"] == "1:1"
    assert items_en[1]["aspect_ratio"] == "3:4" and "English" in items_en[1]["prompt"]
    assert items_en[2]["aspect_ratio"] == "1:1" and "Diameter 5.5cm" in items_en[2]["prompt"] and "直径" not in items_en[2]["prompt"]

    items_zh = image_studio.build_ecommerce_image_plan(
        product_name="宠物弹力球",
        size_spec="直径 5.5cm",
        categories=["intro", "dimensions"],
        target_language="zh",
    )
    assert "Simplified Chinese" in items_zh[0]["prompt"]
    assert "直径 5.5cm" in items_zh[1]["prompt"]

    items_none = image_studio.build_ecommerce_image_plan(
        product_name="宠物弹力球",
        size_spec="直径 5.5cm",
        categories=["dimensions"],
        target_language="none",
    )
    assert "STRICTLY ZERO text" in items_none[0]["prompt"]

    # 2. 验证 Web API 提交、隔离、运行回传、打包 ZIP、存产品库与单张重抽
    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    orig_img_start = image_studio.image_studio_worker.start
    orig_img_trigger = image_studio.image_studio_worker.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.start = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.trigger = lambda: None  # type: ignore[method-assign]

    prod_src = tmp_path / "src_ball.png"
    Image.new("RGBA", (800, 800), (40, 110, 230, 255)).save(prod_src)
    prod = create_product(prod_src, name="蓝色弹力球", category="宠物玩具", size_spec="直径 5.5cm")

    try:
        with TestClient(app) as admin_c, TestClient(app) as emp1_c, TestClient(app) as emp2_c:
            _register_and_login(admin_c, "img_admin", "pass1234", "管理员")
            _register_and_login(emp1_c, "img_emp1", "pass1234", "设计师甲")
            _register_and_login(emp2_c, "img_emp2", "pass1234", "设计师乙")

            r_st = emp1_c.get("/api/image-studio/status")
            assert r_st.status_code == 200 and r_st.json()["ready"] is True

            # 设计师甲从产品库直接建单（主图 + 尺寸详情，2 张）
            r_create = emp1_c.post(
                "/api/image-studio/jobs",
                data={
                    "product_id": prod["product_id"],
                    "selling_points": "防咬硅胶, 智能滚动",
                    "categories": "main,dimensions",
                    "target_language": "en",
                    "aspect_ratio": "auto",
                    "resolution": "2K",
                },
            )
            assert r_create.status_code == 200, r_create.text
            job = r_create.json()
            jid = job["job_id"]
            assert job["product_name"] == "蓝色弹力球"
            assert job["size_spec"] == "直径 5.5cm"
            assert job["items_total"] == 2
            assert (image_studio.image_studio_job_dir(jid) / "input" / f"ref_{jid}.jpg").exists()

            # 隔离与人员分类筛选验证：设计师乙传 limit=2000 或伪造 owner_user_id 也看不到甲的任务；管理员可按员工 ID 与状态精准筛选
            emp1_uid = job["owner_user_id"]
            assert len(emp2_c.get(f"/api/image-studio/jobs?limit=2000&owner_user_id={emp1_uid}").json()) == 0
            assert emp2_c.post(f"/api/image-studio/jobs/{jid}/retry").status_code == 403
            assert len(admin_c.get("/api/image-studio/jobs?limit=2000").json()) == 1
            assert len(admin_c.get(f"/api/image-studio/jobs?owner_user_id={emp1_uid}&status=queued").json()) == 1
            assert len(admin_c.get(f"/api/image-studio/jobs?owner_user_id={emp1_uid}&status=done").json()) == 0
            assert len(admin_c.get("/api/image-studio/jobs?scope=mine").json()) == 0

            # 模拟 Ego Lite 子进程完成两张出图并写 flow_progress.json
            class FakePopen:
                def __init__(self, cmd, **kwargs):
                    self.returncode = 0
                    root = image_studio.image_studio_job_dir(jid)
                    spec = json.loads((root / "flow_run_spec.json").read_text(encoding="utf-8"))
                    res_map = {}
                    for it in spec["items"]:
                        out_p = Path(it["output_abs"])
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        Image.new("RGB", (1024, 1024), (245, 248, 255)).save(out_p, format="PNG")
                        res_map[it["item_id"]] = {
                            "status": "done",
                            "output_path": out_p.as_posix(),
                            "width": 1024,
                            "height": 1024,
                            "error": "",
                        }
                    Path(spec["progress_path"]).write_text(
                        json.dumps(
                            {
                                "phase": "done",
                                "project_url": "https://flow.google.com/project/mock-proj-01",
                                "message": "全部完成",
                                "results": res_map,
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )

                def poll(self):
                    return 0

                def communicate(self, timeout=15):
                    return ("FLOW_BATCH_RESULT:{\"ok\":true}", "")

                def kill(self):
                    pass

            monkeypatch.setattr(image_studio.subprocess, "Popen", FakePopen)
            done_job = image_studio.run_image_studio_job(jid)
            assert done_job["status"] == "done"
            assert done_job["items_done"] == 2
            assert done_job["flow_project_url"] == "https://flow.google.com/project/mock-proj-01"

            # 打包下载 ZIP 验证
            r_zip = emp1_c.get(f"/api/image-studio/jobs/{jid}/download-zip")
            assert r_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
                assert len(zf.namelist()) == 2

            # 一键存入共享产品库验证
            r_save = emp1_c.post(
                f"/api/image-studio/jobs/{jid}/items/main_01/save-to-library",
                json={"name": "蓝色弹力球影棚主图", "size_spec": "直径 5.5cm"},
            )
            assert r_save.status_code == 200
            assert any(p["name"] == "蓝色弹力球影棚主图" for p in list_products())

            # 单张改词重抽验证：仅 main_01 重置为 pending，dimensions_01 仍保留 done
            r_regen = emp1_c.post(
                f"/api/image-studio/jobs/{jid}/items/main_01/regenerate",
                json={"prompt": "Custom studio macro shot with warm rim light"},
            )
            assert r_regen.status_code == 200
            regen_job = r_regen.json()
            assert regen_job["status"] == "queued"
            by_id = {it["item_id"]: it for it in regen_job["items"]}
            assert by_id["main_01"]["status"] == "pending"
            assert "Custom studio macro shot" in by_id["main_01"]["prompt"]
            assert by_id["dimensions_01"]["status"] == "done"

            # 防裂图回归校验：若 flow_progress.json 对不存在的文件误报 done，后端必须拦截回退为 pending 且清空 output_rel
            root_j = image_studio.image_studio_job_dir(jid)
            fake_prog = root_j / "flow_progress.json"
            fake_prog.write_text(
                json.dumps(
                    {
                        "phase": "generating",
                        "message": "测试防裂图",
                        "results": {
                            "main_01": {
                                "status": "done",
                                "output_path": (root_j / "outputs" / "not_exist.png").as_posix(),
                                "error": "",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            image_studio._sync_progress_file_into_db(jid, fake_prog, root_j)
            checked = image_studio.get_image_studio_job(jid)
            checked_main = next(it for it in checked["items"] if it["item_id"] == "main_01")
            assert checked_main["status"] == "pending"
            assert checked_main["output_rel"] == ""

            # 幂等零冗余写库验证：相同 flow_progress.json 二次同步不应再调用 update_image_studio_job（杜绝每 2 秒触发前端重下）
            orig_upd = image_studio.update_image_studio_job
            upd_calls = 0

            def spy_upd(*a, **kw):
                nonlocal upd_calls
                upd_calls += 1
                return orig_upd(*a, **kw)

            monkeypatch.setattr(image_studio, "update_image_studio_job", spy_upd)
            image_studio._sync_progress_file_into_db(jid, fake_prog, root_j)
            assert upd_calls == 0
            monkeypatch.setattr(image_studio, "update_image_studio_job", orig_upd)

            # 跨产品防串图项目隔离验证：新建第 2 个生图任务时，flow_run_spec.json 的 project_url 必须为空（新建独立项目），不得串用第 1 单的 mock-proj-01
            r_create2 = emp1_c.post(
                "/api/image-studio/jobs",
                data={
                    "product_id": prod["product_id"],
                    "product_name": "仙人掌猫抓玩具",
                    "categories": "main",
                    "target_language": "en",
                },
            )
            assert r_create2.status_code == 200
            jid2 = r_create2.json()["job_id"]
            captured_proj_urls: dict[str, str] = {}

            class InspectSpecPopen:
                def __init__(self, cmd, **kwargs):
                    self.returncode = 0
                    for cand_id in (jid, jid2):
                        sp_file = image_studio.image_studio_job_dir(cand_id) / "flow_run_spec.json"
                        if sp_file.exists() and cand_id not in captured_proj_urls:
                            raw_sp = json.loads(sp_file.read_text(encoding="utf-8"))
                            if raw_sp.get("job_id") == cand_id and str(cand_id) in " ".join(cmd):
                                captured_proj_urls[cand_id] = raw_sp.get("project_url", "")

                def poll(self):
                    return 0

                def communicate(self, timeout=15):
                    return ("", "")

                def kill(self):
                    pass

            monkeypatch.setattr(image_studio.subprocess, "Popen", InspectSpecPopen)
            monkeypatch.setattr(ds_config, "FLOW_IMAGE_PROJECT_URL", "")
            image_studio.run_image_studio_job(jid2)
            assert captured_proj_urls[jid2] == ""
            image_studio.run_image_studio_job(jid)
            assert captured_proj_urls[jid] == "https://flow.google.com/project/mock-proj-01"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
        image_studio.image_studio_worker.start = orig_img_start  # type: ignore[method-assign]
        image_studio.image_studio_worker.trigger = orig_img_trigger  # type: ignore[method-assign]


def test_image_studio_prompt_localization_and_jpeg_extension_repair(monkeypatch, tmp_path):
    """验证英文尺寸词翻译防中文残留、反原图标尺/底字残留条款，以及 JPEG-in-.png 自动修复为真实 .jpg 与 2K 宽高。"""
    from drama_studio import config as ds_config
    from drama_studio import image_studio

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "IMAGE_STUDIO_DIR", tmp_path / "projects" / "image_studio_jobs")

    en_size = image_studio.format_size_spec_for_language("直径5.5cm，成年人单手可握", "en")
    assert "Diameter" in en_size and "直径" not in en_size

    plan_en = image_studio.build_ecommerce_image_plan(
        product_name="宠物弹力球",
        size_spec="直径5.5cm",
        selling_points="智能滚动, Type-C充电",
        sku_specs="蓝色单个装, 橙色单个装",
        categories=["main", "dimensions", "sku"],
        target_language="en",
    )
    by_id = {it["item_id"]: it for it in plan_en}
    assert "直径" not in by_id["dimensions_01"]["prompt"]
    assert "Diameter 5.5cm" in by_id["dimensions_01"]["prompt"]
    assert "ZERO Chinese characters" in by_id["dimensions_01"]["prompt"]
    assert "strip and remove any overlaid dimension lines" in by_id["sku_01"]["prompt"]
    assert "NO dimension arrows" in by_id["sku_01"]["prompt"]

    # 模拟旧版将 2048x2048 JPEG 误存为 main_01.png 且库里记录了 512x512 缩略图宽高
    src_img = tmp_path / "prod_src.png"
    Image.new("RGB", (400, 400), (40, 110, 230)).save(src_img)
    job = image_studio.create_image_studio_job(
        src_img,
        owner_user_id="u1",
        submitter="王梓栋",
        product_name="宠物弹力球",
        size_spec="直径5.5cm",
        categories=["main"],
    )
    jid = job["job_id"]
    root = image_studio.image_studio_job_dir(jid)
    misnamed_png = root / "outputs" / "main_01.png"
    Image.new("RGB", (2048, 2048), (240, 244, 250)).save(misnamed_png, format="JPEG", quality=90)
    items = job["items"]
    items[0]["status"] = "done"
    items[0]["output_rel"] = "outputs/main_01.png"
    items[0]["width"] = 512
    items[0]["height"] = 512
    image_studio.update_image_studio_job(jid, status="done", items=items)

    repaired_n = image_studio.repair_existing_image_studio_jobs()
    assert repaired_n == 1
    fixed_job = image_studio.get_image_studio_job(jid)
    fixed_it = fixed_job["items"][0]
    assert fixed_it["output_rel"] == "outputs/main_01.jpg"
    assert fixed_it["width"] == 2048 and fixed_it["height"] == 2048
    assert fixed_it["completed_at"] != ""
    assert (root / "outputs" / "main_01.jpg").is_file()
    assert not misnamed_png.exists()


def test_optional_multiview_turnaround_extra_refs_and_quadrant_split(monkeypatch, tmp_path):
    """验证选配 3D 多角度四视图默认不开启、勾选后支持侧/背面多参考图按子项路由及一键无损切分 4 张单视角图。"""
    from drama_studio import config as ds_config
    from drama_studio import image_studio
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "IMAGE_STUDIO_DIR", tmp_path / "projects" / "image_studio_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(image_studio, "resolve_ego_browser_bin", lambda: "ego-browser.exe")

    # 1. 默认不传 categories 时不包含 multiview（确保常规产品不被强塞四视图）
    default_plan = image_studio.build_ecommerce_image_plan(product_name="常规水杯")
    assert all(it["category"] != "multiview" for it in default_plan)

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    orig_img_start = image_studio.image_studio_worker.start
    orig_img_trigger = image_studio.image_studio_worker.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.start = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.trigger = lambda: None  # type: ignore[method-assign]

    front_png = tmp_path / "front.png"
    back_png = tmp_path / "back.png"
    Image.new("RGB", (600, 600), (220, 60, 60)).save(front_png)
    Image.new("RGB", (600, 600), (240, 200, 40)).save(back_png)

    try:
        with TestClient(app) as client:
            _register_and_login(client, "mv_user", "pass1234", "手办设计师")
            with front_png.open("rb") as f_front, back_png.open("rb") as f_back:
                resp = client.post(
                    "/api/image-studio/jobs",
                    data={
                        "product_name": "金色光环手办",
                        "categories": "main,multiview",
                        "multiview_style": "ortho_4",
                        "back_detail_notes": "背面为纯金色圆盘光环，白袍无图案",
                    },
                    files=[
                        ("product_image", ("front.png", f_front, "image/png")),
                        ("extra_images", ("back.png", f_back, "image/png")),
                    ],
                )
            assert resp.status_code == 200, resp.text
            job = resp.json()
            jid = job["job_id"]
            assert job["multiview_style"] == "ortho_4"
            assert "纯金色圆盘光环" in job["back_detail_notes"]
            assert len(job["extra_image_rels"]) == 1
            by_cat = {it["category"]: it for it in job["items"]}
            assert "2x2 four-view orthographic" in by_cat["multiview"]["prompt"]
            assert "纯金色圆盘光环" in by_cat["multiview"]["prompt"]
            assert "Multiple reference photos" in by_cat["multiview"]["prompt"]

            # 2. 模拟运行落盘一张 2048x2048 四色象限四视图，校验 flow_run_spec.json 按项参考图路由
            captured_spec: dict = {}

            class FakeMvPopen:
                def __init__(self, cmd, **kwargs):
                    self.returncode = 0
                    rdir = image_studio.image_studio_job_dir(jid)
                    sp_data = json.loads((rdir / "flow_run_spec.json").read_text(encoding="utf-8"))
                    captured_spec.update(sp_data)
                    res_map = {}
                    for it in sp_data["items"]:
                        out_p = Path(it["output_abs"])
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        canvas = Image.new("RGB", (2048, 2048), (255, 255, 255))
                        if it["category"] == "multiview":
                            canvas.paste((220, 40, 40), (0, 0, 1024, 1024))      # 左上：正视（红）
                            canvas.paste((40, 180, 60), (1024, 0, 2048, 1024))   # 右上：左视（绿）
                            canvas.paste((40, 90, 220), (0, 1024, 1024, 2048))   # 左下：背视（蓝）
                            canvas.paste((230, 180, 30), (1024, 1024, 2048, 2048))  # 右下：右视（黄）
                        canvas.save(out_p, format="JPEG", quality=92)
                        res_map[it["item_id"]] = {"status": "done", "output_path": out_p.as_posix(), "error": ""}
                    Path(sp_data["progress_path"]).write_text(
                        json.dumps({"phase": "done", "message": "ok", "results": res_map}),
                        encoding="utf-8",
                    )

                def poll(self):
                    return 0

                def communicate(self, timeout=15):
                    return ("", "")

                def kill(self):
                    pass

            monkeypatch.setattr(image_studio.subprocess, "Popen", FakeMvPopen)
            image_studio.run_image_studio_job(jid)
            assert len(captured_spec["reference_images"]) == 2
            spec_by_cat = {it["category"]: it for it in captured_spec["items"]}
            assert spec_by_cat["main"]["use_all_refs"] is False
            assert spec_by_cat["multiview"]["use_all_refs"] is True

            # 3. 一键无损切分 4 张单视角白底图，校验 4 个象限中心像素颜色与分辨率 100% 准确
            r_split = client.post(f"/api/image-studio/jobs/{jid}/items/multiview_01/split-views")
            assert r_split.status_code == 200, r_split.text
            split_job = r_split.json()
            assert len(split_job["items"]) == 6  # main_01 + multiview_01 + 4 slices
            slices = [it for it in split_job["items"] if it.get("is_sliced")]
            assert len(slices) == 4
            rdir = image_studio.image_studio_job_dir(jid)
            expected_rgb = [(220, 40, 40), (40, 180, 60), (40, 90, 220), (230, 180, 30)]
            for sl, want_rgb in zip(slices, expected_rgb):
                sp_img = rdir / sl["output_rel"]
                assert sp_img.is_file()
                with Image.open(sp_img) as im:
                    assert im.size == (1000, 1000) or (im.width > 950 and im.width == im.height)
                    px = im.getpixel((im.width // 2, im.height // 2))
                    assert all(abs(px[c] - want_rgb[c]) < 15 for c in range(3))

            # 4. 重抽四视图母图时应自动清理旧切分子图，避免新旧视角混杂
            r_regen = client.post(
                f"/api/image-studio/jobs/{jid}/items/multiview_01/regenerate",
                json={"prompt": ""},
            )
            assert r_regen.status_code == 200
            assert all(not it.get("is_sliced") for it in r_regen.json()["items"])
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
        image_studio.image_studio_worker.start = orig_img_start  # type: ignore[method-assign]
        image_studio.image_studio_worker.trigger = orig_img_trigger  # type: ignore[method-assign]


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


def _make_product_sound_burst_video(out_path: Path, duration_sec: float = 4.6) -> None:
    """生成 4.6s 竖屏测试视频：前后段轻底噪，中间 1.6s~2.9s 有明显的 1800Hz 产品单独音效高潮。"""
    import numpy as np
    import soundfile as sf

    sr = 44100
    n = int(round(duration_sec * sr))
    t = np.arange(n, dtype=np.float32) / sr
    # 轻微环境底噪 + 1.6s~2.9s 强 1800Hz 产品发声高潮
    sig = 0.015 * np.sin(2.0 * np.pi * 220.0 * t)
    burst_mask = (t >= 1.6) & (t <= 2.9)
    sig[burst_mask] += 0.45 * np.sin(2.0 * np.pi * 1800.0 * t[burst_mask])
    stereo = np.stack([sig, sig], axis=-1)

    with tempfile.TemporaryDirectory() as td:
        wav_p = Path(td) / "burst.wav"
        sf.write(str(wav_p), stereo, sr, subtype="PCM_16")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c=#1e3a5f:s=720x1280:d={duration_sec:.3f}:r=24",
                "-i",
                str(wav_p),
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
            ],
            check=True,
        )


def test_video_dubbing_studio_kokoro_uvr_and_api_lifecycle(monkeypatch, tmp_path):
    """验证视频配音工坊完整闭环：产品原声峰值检测 + 员工隔离 + 本地 Kokoro 试听/合成 + UVR5 去人声保产品音 + 双色字幕 + 活跃保护。"""
    from drama_studio import config as ds_config
    from drama_studio import dubbing as ds_dub
    from drama_studio.remake_autofix import count_active_workbench_tasks
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "DUBBING_JOBS_DIR", tmp_path / "dubbing_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    src_video = tmp_path / "squeaky_toy_demo.mp4"
    _make_product_sound_burst_video(src_video, duration_sec=4.6)

    try:
        with TestClient(app) as admin_client, TestClient(app) as emp1_client, TestClient(app) as emp2_client:
            # 1. 注册管理员与两位普通员工
            admin_u = _register_and_login(admin_client, "dub_admin", "pass1234", "管理员")
            emp1_u = _register_and_login(emp1_client, "dub_emp1", "pass1234", "小张")
            _register_and_login(emp2_client, "dub_emp2", "pass1234", "小王")
            assert admin_u["role"] == "admin"

            # 2. 状态接口应返回 14 个音色与风格列表
            r_st = emp1_client.get("/api/dubbing/status")
            assert r_st.status_code == 200, r_st.text
            st = r_st.json()
            assert len(st["voices"]) >= 12
            assert "solo_hook" in st["styles"]
            assert "duo_dialogue" in st["styles"]
            kokoro_ready = bool(st["kokoro_ready"])
            uvr_ready = bool(st["uvr_ready"])

            # 3. emp1 上传带 1.6s~2.9s 1800Hz 产品发声高潮的视频创建配音任务
            with src_video.open("rb") as vf:
                r_create = emp1_client.post(
                    "/api/dubbing/jobs",
                    files={"video_file": ("squeaky_toy_demo.mp4", vf, "video/mp4")},
                    data={
                        "title": "发声宠物球英文配音",
                        "bg_mode": "keep_all",
                        "script_style": "duo_dialogue",
                        "product_brief": "Interactive squeaky pet ball",
                    },
                )
            assert r_create.status_code == 200, r_create.text
            job = r_create.json()
            dub_id = job["dub_id"]
            assert job["status"] == "draft"
            assert 4.3 <= float(job["duration_sec"]) <= 4.9
            assert job["contact_sheet_rel"] == "contact_sheet.jpg"
            assert (ds_dub.dubbing_job_dir(dub_id) / "contact_sheet.jpg").exists()
            # 应自动检测到 1.6s~2.9s 附近的产品发声高潮段
            peaks = job["audio_peaks"]
            assert len(peaks) >= 1, f"未检测到 1.6s~2.9s 产品发声峰值: {peaks}"
            assert any(p["start_sec"] <= 2.3 and p["end_sec"] >= 2.0 for p in peaks), f"峰值区间异常: {peaks}"

            # 4. 权限隔离校验：emp2 不可见也不可访问，admin 可见且可按员工筛选
            assert len(emp2_client.get("/api/dubbing/jobs").json()) == 0
            assert emp2_client.get(f"/api/dubbing/jobs/{dub_id}").status_code == 403
            r_adm_list = admin_client.get(f"/api/dubbing/jobs?limit=2000&owner_user_id={emp1_u['user_id']}")
            assert r_adm_list.status_code == 200
            adm_items = r_adm_list.json()
            assert len(adm_items) == 1
            assert adm_items[0]["dub_id"] == dub_id

            # 5. 保存双人英文对话脚本（严格错开 1.6s~2.9s 产品原声高潮段）
            script_payload = {
                "bg_mode": "keep_all",
                "bg_volume": 0.9,
                "duck_level": "medium",
                "voice_volume": 1.1,
                "burn_subtitles": True,
                "lines": [
                    {
                        "line_id": "L01",
                        "speaker": "A",
                        "voice": "af_heart",
                        "start_sec": 0.1,
                        "speed": 1.08,
                        "text": "Wait, hear that?",
                    },
                    {
                        "line_id": "L02",
                        "speaker": "B",
                        "voice": "am_michael",
                        "start_sec": 3.05,
                        "speed": 1.08,
                        "text": "My dog goes wild!",
                    },
                ],
            }
            r_put = emp1_client.put(f"/api/dubbing/jobs/{dub_id}/script", json=script_payload)
            assert r_put.status_code == 200, r_put.text
            saved = r_put.json()
            assert len(saved["lines"]) == 2
            assert saved["lines"][0]["voice"] == "af_heart"
            assert saved["lines"][1]["voice"] == "am_michael"

            # 6. 若本机已装好 Kokoro-82M 模型，实测单句试听 + 全链路混音合成（含侧链闪避 + 双色 ASS 字幕 + 1800Hz 原声保留）
            if kokoro_ready:
                r_prev = emp1_client.post(
                    "/api/dubbing/preview-line",
                    json={"text": "Wait, listen to this!", "voice": "af_heart", "speed": 1.05},
                )
                assert r_prev.status_code == 200, r_prev.text
                assert r_prev.headers["content-type"].startswith("audio/wav")
                assert r_prev.content[:4] == b"RIFF"
                assert len(r_prev.content) > 15000

                # 6a. keep_all + burn_subtitles=True
                done_keep = ds_dub.render_dubbing_job(dub_id)
                assert done_keep["status"] == "done", done_keep.get("error_text")
                out_keep = ds_dub.dubbing_job_dir(dub_id) / done_keep["output_video_rel"]
                assert out_keep.exists() and out_keep.stat().st_size > 10_000
                meta_keep = probe_media(out_keep)
                assert meta_keep["has_audio"] is True
                assert 4.2 <= meta_keep["duration_sec"] <= 5.0
                # 1.8s~2.7s 为留白的产品发声高潮段，主频必须仍是 1800Hz（原声完整保留）
                f_keep = _dominant_freq_hz(out_keep, 1.85, 0.75)
                assert 1700.0 <= f_keep <= 1900.0, f"keep_all 应完整保留 1800Hz 产品声，实测 {f_keep:.1f}Hz"

                # 6b. 若 UVR5 Kim_Vocal_2.onnx 就绪，再测 strip_vocals + burn_subtitles=False（-c:v copy 极速直拷）
                if uvr_ready:
                    ds_dub.update_dubbing_job(dub_id, bg_mode="strip_vocals", burn_subtitles=False)
                    done_uvr = ds_dub.render_dubbing_job(dub_id)
                    assert done_uvr["status"] == "done", done_uvr.get("error_text")
                    assert (ds_dub.dubbing_job_dir(dub_id) / "audio" / "stripped_vocals.wav").exists()
                    assert (ds_dub.dubbing_job_dir(dub_id) / "audio" / "bg_stem.wav").exists()
                    out_uvr = ds_dub.dubbing_job_dir(dub_id) / done_uvr["output_video_rel"]
                    assert out_uvr.exists()
                    f_uvr = _dominant_freq_hz(out_uvr, 1.85, 0.75)
                    assert 1700.0 <= f_uvr <= 1900.0, f"strip_vocals 去人声后仍应保留 1800Hz 产品声，实测 {f_uvr:.1f}Hz"

            # 7. 验证 POST /api/dubbing/jobs/{dub_id}/ai-script 派单接口（防 _resolve_worktree_selector 参数签名回归）
            import subprocess as sp

            monkeypatch.setattr(ds_dub, "resolve_orca_bin", lambda: "orca.exe")
            monkeypatch.setattr(ds_dub, "_resolve_worktree_selector", lambda: "wt_test_dub")
            monkeypatch.setattr(
                ds_dub,
                "ensure_orca_coordinator",
                lambda wt, **kw: {"coordinator_handle": "term_coord_dub", "run_id": "run_dub_1"},
            )
            monkeypatch.setattr(ds_dub, "_wait_worker_start_cooldown", lambda *a, **kw: 0.0)
            captured_cmds: list[list[str]] = []

            def _fake_dub_orca(cmd, timeout_sec=45.0):
                captured_cmds.append(list(cmd))
                return sp.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "dispatchId": "ctx_dub_dispatch_001",
                                "runId": "run_dub_1",
                                "terminal": "term_dub_worker_001",
                                "state": "running",
                            },
                        }
                    ),
                    stderr="",
                )

            monkeypatch.setattr(ds_dub, "_run_orca_cli", _fake_dub_orca)
            r_ai = emp1_client.post(
                f"/api/dubbing/jobs/{dub_id}/ai-script",
                json={"style": "duo_dialogue", "product_brief": "Squeaky pet ball", "extra_instruction": "Short punchy lines"},
            )
            assert r_ai.status_code == 200, r_ai.text
            ai_job = r_ai.json()
            assert ai_job["script_status"] == "generating"
            assert ai_job["script_session_id"] == "ctx_dub_dispatch_001"
            assert (ds_dub.dubbing_job_dir(dub_id) / "dubbing_brief.md").exists()
            assert (ds_dub.dubbing_job_dir(dub_id) / "dubbing_worker_prompt.md").exists()
            assert "--no-sync" in (ds_dub.dubbing_job_dir(dub_id) / "dubbing_brief.md").read_text(encoding="utf-8")
            assert len(captured_cmds) == 1
            assert "--task-title" in captured_cmds[0]
            assert "--title" not in captured_cmds[0]
            assert "--spec-file" in captured_cmds[0]

            # 7b. 验证 AI 脚本提交与失败回写助手函数
            ai_saved = ds_dub.save_dubbing_script(
                dub_id,
                lines=script_payload["lines"],
                from_agent=True,
            )
            assert ai_saved["script_status"] == "ready"
            assert "2 句" in ai_saved["script_progress_text"]
            ai_fail = ds_dub.mark_dubbing_script_failed(dub_id, "模拟超时")
            assert ai_fail["script_status"] == "failed"

            # 8. 验证活跃任务计数（防止热重启打断正在合成的配音）
            ds_dub.update_dubbing_job(dub_id, status="rendering")
            busy = count_active_workbench_tasks()
            assert busy["rendering_dubbings"] == 1
            assert busy["total_busy"] >= 1

            # 9. 清理删除（先将状态恢复为 done 才允许删除，顺带验证 rendering 态防误删保护）
            assert emp1_client.delete(f"/api/dubbing/jobs/{dub_id}").status_code == 400
            ds_dub.update_dubbing_job(dub_id, status="done")
            r_del = emp1_client.delete(f"/api/dubbing/jobs/{dub_id}")
            assert r_del.status_code == 200
            assert len(emp1_client.get("/api/dubbing/jobs").json()) == 0
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
















