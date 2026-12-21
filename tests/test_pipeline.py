"""端到端自动化测试：覆盖项目存储、拉片切镜、TTS 适配器校验、FFmpeg 全链路剪辑与 FastAPI 接口。"""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from drama_studio.analyzer import ingest_reference_video
from drama_studio.demo import _make_demo_clip, create_demo_project
from drama_studio.h3_client import MiniMaxH3Client, align_dim_32, align_frames_grid
from drama_studio.renderer import _apply_ass_highlights, _split_subtitle_chunks, render_project
from drama_studio.storage import attach_shot_image, create_project, load_project, probe_media, project_dir
from drama_studio.tts import TTSConfigError, get_tts_adapter, list_tts_providers
from drama_studio.web.app import app


def test_subtitle_chunking_and_highlighting():
    text = "老板放话：【三天卖不空】这批货，直接让我卷铺盖走人！"
    chunks = _split_subtitle_chunks(text, max_chars=13)
    assert len(chunks) >= 2
    joined = "".join(chunks)
    assert "【三天卖不空】" in joined

    styled = _apply_ass_highlights("【三天卖不空】这批货", ["这批货"], beat="hook")
    assert "【" not in styled and "】" not in styled
    assert r"\c&H00D8FF&" in styled
    assert "三天卖不空" in styled

    # 回归测试：【】内部包含标点符号（如【夫君~！】）时不可被劈成残留括号
    bracket_chunks = _split_subtitle_chunks("【夫君~！】", max_chars=13)
    assert bracket_chunks == ["【夫君~！】"]
    bracket_styled = _apply_ass_highlights(bracket_chunks[0], [], beat="meme")
    assert "【" not in bracket_styled and "】" not in bracket_styled
    assert "夫君~！" in bracket_styled


def test_tts_providers_unconfigured_graceful_error():
    providers = list_tts_providers()
    ids = {p["id"] for p in providers}
    assert {"none", "minimax", "doubao", "fish_audio"}.issubset(ids)

    try:
        get_tts_adapter("none")
        assert False, "provider='none' 应抛出 TTSConfigError"
    except TTSConfigError:
        pass


def test_demo_render_and_reference_ingest_end_to_end():
    pid = "test_e2e_coffee_twist"
    ref_pid = "test_e2e_ref_ingest"
    try:
        # 1. 创建完整 4 镜多分辨率/帧率 + 静态产品图混合 Demo 并渲染成片
        proj = create_demo_project(project_id=pid, overwrite=True)
        assert len(proj.shots) == 4

        result = render_project(pid, output_name="e2e_final.mp4")
        out_path = Path(result["output_path"])
        assert out_path.exists()
        assert result["width"] == 1080
        assert result["height"] == 1920
        assert abs(result["fps"] - 30.0) < 0.5
        assert result["has_audio"] is True
        assert result["duration_sec"] > 8.5

        meta = probe_media(out_path)
        assert meta["has_video"] and meta["has_audio"]

        # 2. 用刚才渲染出来的多转场成片作为“爆款参考视频”反向测试拉片切镜与抽帧接触表！
        create_project(title="拉片测试项目", project_id=ref_pid, mode="reference_remake")
        analysis = ingest_reference_video(ref_pid, out_path, skip_asr=True, seed_shots=True)
        assert analysis.duration_sec > 8.5
        assert len(analysis.shots) >= 2
        assert analysis.contact_sheet
        assert (project_dir(ref_pid) / analysis.contact_sheet).exists()
        assert (project_dir(ref_pid) / "reference" / "analysis_brief.md").exists()
    finally:
        shutil.rmtree(project_dir(pid), ignore_errors=True)
        shutil.rmtree(project_dir(ref_pid), ignore_errors=True)


def test_web_api_endpoints(monkeypatch, tmp_path):
    from drama_studio import config as ds_config
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    pid = "test_web_api_proj"
    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    try:
        with TestClient(app) as client:
            r = client.get("/")
            assert r.status_code == 200
            assert "爆款视频复刻工作台" in r.text

            r_studio = client.get("/studio")
            assert r_studio.status_code == 200
            assert "AI 短剧带货工作台" in r_studio.text

            r = client.post(
                "/api/projects",
                json={"title": "API测试短剧", "project_id": pid, "mode": "original", "aspect_ratio": "9:16"},
            )
            assert r.status_code == 200
            assert r.json()["project_id"] == pid

            r = client.post(
                f"/api/projects/{pid}/shots",
                json={"beat": "hook", "dialogue": "测试【高亮词】台词"},
            )
            assert r.status_code == 200
            shot_id = r.json()["shot_id"]

            r = client.patch(
                f"/api/projects/{pid}/shots/{shot_id}",
                json={"review_note": "把运镜改成急推", "transition_out": "flash_white"},
            )
            assert r.status_code == 200
            assert r.json()["review_note"] == "把运镜改成急推"
            assert r.json()["transition_out"] == "flash_white"

            r = client.get("/api/meta")
            assert r.status_code == 200
            assert "audio_library" in r.json()
            assert len(r.json()["audio_library"]["sfx"]) >= 5
            assert "h3" in r.json()

            # 不带 probe=true 不发外网请求，直接返回配置状态
            r_h3 = client.get("/api/h3/status")
            assert r_h3.status_code == 200
            assert r_h3.json()["online"] is None
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
        shutil.rmtree(project_dir(pid), ignore_errors=True)


def test_h3_client_alignment_and_offline_mock_generation():
    # 1. 参数网格与 32 倍数对齐校验
    assert align_dim_32(770) == 768
    assert align_dim_32(736) == 736
    assert align_frames_grid(30) == 39
    assert align_frames_grid(73) == 73
    assert align_frames_grid(124) == 124

    # 2. 全离线 Mock 端到端：内网失败自动切公网 -> 提交 i2v -> 轮询 done -> 下载真实 MP4 -> 自动挂靠分镜
    pid = "test_h3_offline_mock"
    try:
        proj = create_project(title="H3离线测试", project_id=pid, aspect_ratio="9:16")
        from PIL import Image
        from drama_studio.models import Shot
        from drama_studio.storage import save_project

        proj.shots = [
            Shot(
                shot_id="S01",
                order=1,
                beat="hook",
                i2v_prompt="镜头急推，咖啡颗粒倾泻入水",
            )
        ]
        save_project(proj)

        tmp_root = project_dir(pid) / "_mock_tmp"
        tmp_root.mkdir(exist_ok=True)
        img_path = tmp_root / "ff.png"
        Image.new("RGB", (64, 64), (200, 160, 40)).save(img_path)
        attach_shot_image(pid, "S01", img_path, kind="first_frame")

        fake_mp4 = tmp_root / "fake_out.mp4"
        _make_demo_clip(fake_mp4, "#334155", 480, 864, 1.0, 24)
        fake_mp4_bytes = fake_mp4.read_bytes()

        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen_urls.append(url)
            # 模拟内网超时失败，验证自动切换公网兜底
            if url.startswith("http://192.0.2.10:8100"):
                raise httpx.ConnectTimeout("simulated LAN timeout")
            if url.endswith("/health"):
                return httpx.Response(200, json={"ok": True, "queue_pending": 0, "queue_running": 0})
            assert request.headers.get("X-API-Key") == "dummy-test-key"
            if url.endswith("/generate/i2v"):
                body = request.read()
                assert b"reference_images" in body
                return httpx.Response(200, json={"job_id": "mockjob01", "status": "queued", "auto_enhanced": True})
            if "/jobs/mockjob01/video" in url:
                return httpx.Response(200, content=fake_mp4_bytes, headers={"content-type": "video/mp4"})
            if "/jobs/mockjob01" in url:
                return httpx.Response(200, json={"job_id": "mockjob01", "status": "done", "progress": 1.0})
            return httpx.Response(404)

        mock_client = httpx.Client(transport=httpx.MockTransport(handler))
        h3 = MiniMaxH3Client(
            primary_url="http://192.0.2.10:8100/api/v1",
            fallback_url="https://h3-fallback.example.test/api/v1",
            api_key="dummy-test-key",
            http_client=mock_client,
        )
        res = h3.generate_for_shot(pid, "S01", mode="i2v", preset="hd", total_frames=73, wait_step_sec=1)
        assert res["job_id"] == "mockjob01"
        assert res["route"] == "公网"
        assert any("h3-fallback.example.test" in u for u in seen_urls)

        reloaded = load_project(pid)
        cand = reloaded.shots[0].selected_candidate()
        assert cand is not None
        assert cand.width == 480 and cand.height == 864
        assert "H3 i2v 736x1280 25步" in cand.label
    finally:
        shutil.rmtree(project_dir(pid), ignore_errors=True)
