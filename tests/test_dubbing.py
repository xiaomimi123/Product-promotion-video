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

    # 8. 验证活跃任务计数与服务重启 rendering 孤儿任务自愈保护
            ds_dub.update_dubbing_job(dub_id, status="rendering")
            busy = count_active_workbench_tasks()
            assert busy["rendering_dubbings"] == 1
            assert busy["total_busy"] >= 1
            # 模拟服务重启时调用 recover_interrupted_dubbing_jobs()：自动解锁为 failed 可重试/可删除
            assert emp1_client.delete(f"/api/dubbing/jobs/{dub_id}").status_code == 400
            recovered_n = ds_dub.recover_interrupted_dubbing_jobs()
            assert recovered_n == 1
            after_rec = ds_dub.get_dubbing_job(dub_id)
            assert after_rec["status"] == "failed"
            assert "重启" in after_rec["error_text"]

            # 9. 清理删除
            r_del = emp1_client.delete(f"/api/dubbing/jobs/{dub_id}")
            assert r_del.status_code == 200
            assert len(emp1_client.get("/api/dubbing/jobs").json()) == 0
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


def test_sqlite_online_hot_backup_and_dubbing_intermediate_cleanup(monkeypatch, tmp_path):
    """验证 P3：SQLite 在线无锁热备份与 N 天轮转 + 配音超期中间 WAV 与废弃草稿自动瘦身（永久保留最终成片 MP4）。"""
    import sqlite3
    from datetime import datetime, timedelta, timezone

    from drama_studio import config as ds_config
    from drama_studio import dubbing as ds_dub
    from drama_studio.remake_store import _connect, backup_remake_db

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "DUBBING_JOBS_DIR", tmp_path / "projects" / "dubbing_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    src_vid = tmp_path / "clip.mp4"
    _make_demo_clip(src_vid, "#1e293b", 720, 1280, 1.5, 24)

    # 1. 创建 3 条配音记录：1 条 10 天前已完成、1 条 10 天前废弃草稿、1 条刚刚新建草稿
    done_old = ds_dub.create_dubbing_job(src_vid, owner_user_id="u1", submitter="小张", title="旧配音成片")
    draft_old = ds_dub.create_dubbing_job(src_vid, owner_user_id="u1", submitter="小张", title="旧废弃草稿")
    draft_new = ds_dub.create_dubbing_job(src_vid, owner_user_id="u1", submitter="小张", title="刚导入草稿")

    done_root = ds_dub.dubbing_job_dir(done_old["dub_id"])
    (done_root / "audio").mkdir(parents=True, exist_ok=True)
    (done_root / "lines").mkdir(parents=True, exist_ok=True)
    (done_root / "output").mkdir(parents=True, exist_ok=True)
    (done_root / "audio" / "source_44k.wav").write_bytes(b"WAV" * 4000)
    (done_root / "lines" / "L01.wav").write_bytes(b"WAV" * 2000)
    out_mp4 = done_root / "output" / "dubbed_final.mp4"
    out_mp4.write_bytes(b"MP4" * 5000)
    ds_dub.update_dubbing_job(done_old["dub_id"], status="done", output_video_rel="output/dubbed_final.mp4")

    old_iso = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            "UPDATE dubbing_jobs SET updated_at = ?, created_at = ? WHERE dub_id IN (?, ?)",
            (old_iso, old_iso, done_old["dub_id"], draft_old["dub_id"]),
        )
        conn.commit()

    # 2. 验证 SQLite 在线热备份与保留份数轮转（生成 4 天快照，keep_days=3 应自动淘汰最早那份）
    bdir = tmp_path / "projects" / "backups"
    for dtag in ("2026-12-25", "2026-12-26", "2026-12-27", "2026-12-28"):
        b_res = backup_remake_db(keep_days=3, backup_dir=bdir, date_tag=dtag)
    assert b_res["kept_count"] == 3
    assert "remake_2026-12-25.db" in b_res["pruned"]
    assert not (bdir / "remake_2026-12-25.db").exists()
    latest_snap = bdir / "remake_2026-12-28.db"
    assert latest_snap.exists() and latest_snap.stat().st_size > 4096
    with sqlite3.connect(str(latest_snap)) as bconn:
        cnt = bconn.execute("SELECT COUNT(*) FROM dubbing_jobs").fetchone()[0]
        assert cnt == 3

    # 3. 验证配音中间缓存与超期废弃草稿清理（dry_run 先预览不删，正式执行后保留成片 MP4 与新草稿）
    preview = ds_dub.cleanup_old_dubbing_intermediates(retention_days=7, dry_run=True)
    assert preview["dubbing_done_cleaned"] == 1
    assert preview["dubbing_abandoned_drafts_removed"] == 1
    assert (done_root / "audio" / "source_44k.wav").exists()

    cleaned = ds_dub.cleanup_old_dubbing_intermediates(retention_days=7, dry_run=False)
    assert cleaned["dubbing_done_cleaned"] == 1
    assert cleaned["dubbing_abandoned_drafts_removed"] == 1
    assert cleaned["dubbing_files_removed"] >= 3
    # 最终成片与原片 100% 完好，中间 WAV 已清空
    assert out_mp4.exists()
    assert not (done_root / "audio" / "source_44k.wav").exists()
    assert not (done_root / "lines" / "L01.wav").exists()
    # 10 天前废弃草稿已彻底移除，刚新建草稿完好无损
    remaining_ids = {j["dub_id"] for j in ds_dub.list_dubbing_jobs(limit=20)}
    assert done_old["dub_id"] in remaining_ids
    assert draft_new["dub_id"] in remaining_ids
    assert draft_old["dub_id"] not in remaining_ids


def test_remake_auto_dubbing_linkage_into_studio(monkeypatch, tmp_path):
    """验证功能 1：新建复刻勾选『出片后自动送入视频配音工作台』后，成片完成瞬间幂等创建配音工作台草稿（优先纯净版）并自动触发 AI 英文脚本初稿。"""
    from drama_studio import config as ds_config
    from drama_studio import dubbing as ds_dub
    from drama_studio.remake_store import update_remake_job
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "DUBBING_JOBS_DIR", tmp_path / "projects" / "dubbing_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "REMAKE_AUTO_AGENT_ENABLED", True)

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    try:
        ref_vid = tmp_path / "ref_toy.mp4"
        _make_product_sound_burst_video(ref_vid, duration_sec=4.0)
        prod_img = tmp_path / "toy_prod.png"
        Image.new("RGB", (512, 512), (30, 120, 240)).save(prod_img)

        dispatched_calls: list[dict] = []

        def _fake_dispatch_script(dub_id: str, *, style: str = "solo_hook", product_brief: str = "", **kw):
            dispatched_calls.append({"dub_id": dub_id, "style": style, "product_brief": product_brief})
            return ds_dub.update_dubbing_job(
                dub_id,
                script_status="generating",
                script_progress_text="AI 正在撰写英文对话初稿...",
            )

        monkeypatch.setattr(ds_dub, "resolve_orca_bin", lambda: "orca.exe")
        monkeypatch.setattr(ds_dub, "dispatch_dubbing_script_agent", _fake_dispatch_script)

        with TestClient(app) as client:
            _register_and_login(client, "admin_link", "pass1234", "管理员")
            r_sub = client.post(
                "/api/remake/jobs",
                data={
                    "title": "蓝色飞碟球 · 纯换品",
                    "mode": "swap",
                    "note": "换浅木地板，突出耐咬发声",
                    "product_size_spec": "直径约 15cm",
                    "auto_dubbing": "true",
                    "auto_dub_style": "duo_dialogue",
                    "auto_dub_bg_mode": "strip_vocals",
                    "auto_dub_auto_script": "true",
                },
                files={
                    "reference_video": ("ref_toy.mp4", ref_vid.read_bytes(), "video/mp4"),
                    "product_image": ("toy_prod.png", prod_img.read_bytes(), "image/png"),
                },
            )
            assert r_sub.status_code == 200, r_sub.text
            created_rm = r_sub.json()
            rm_id = created_rm["job_id"]
            assert created_rm["auto_dubbing"] is True
            assert created_rm["auto_dub_style"] == "duo_dialogue"
            assert created_rm["auto_dub_bg_mode"] == "strip_vocals"
            assert created_rm["auto_dub_auto_script"] is True
            assert created_rm["linked_dub_id"] == ""

            # 尚未完成渲染时调用 ensure_linked_dubbing_for_remake_job 应返回 None（不提前创建残缺草稿）
            assert ds_dub.ensure_linked_dubbing_for_remake_job(rm_id) is None

            # 模拟双卡渲染合成出无字幕纯净母版与贴字终稿
            rdir = remake_job_dir(rm_id)
            clean_mp4 = rdir / "output" / "remake_clean.mp4"
            sub_mp4 = rdir / "output" / "remake_subtitled.mp4"
            clean_mp4.write_bytes(ref_vid.read_bytes())
            sub_mp4.write_bytes(ref_vid.read_bytes())
            update_remake_job(
                rm_id,
                status="done",
                output_clean_rel="output/remake_clean.mp4",
                output_subtitled_rel="output/remake_subtitled.mp4",
            )

            # 合成完成瞬间自动送入配音工作台（status 严格保持 draft 留给员工改词试听，绝不直接塞进成片库）
            dub_draft = ds_dub.ensure_linked_dubbing_for_remake_job(rm_id)
            assert dub_draft is not None
            assert dub_draft["status"] == "draft"
            assert dub_draft["source_remake_job_id"] == rm_id
            assert dub_draft["bg_mode"] == "strip_vocals"
            assert dub_draft["script_style"] == "duo_dialogue"
            assert "直径约 15cm" in dub_draft["product_brief"]
            assert "突出耐咬发声" in dub_draft["product_brief"]
            assert dub_draft["script_status"] == "generating"
            assert len(dispatched_calls) == 1
            assert dispatched_calls[0]["dub_id"] == dub_draft["dub_id"]

            # 再次调用（如执行重合成 recomposite）必须 100% 幂等复用同一配音工作台项目，绝不重复建多条草稿
            dub_again = ds_dub.ensure_linked_dubbing_for_remake_job(rm_id)
            assert dub_again is not None
            assert dub_again["dub_id"] == dub_draft["dub_id"]
            assert len(dispatched_calls) == 1
            assert len(client.get("/api/dubbing/jobs").json()) == 1

            # 复刻任务详情已写回 linked_dub_id，方便前端一键打开对应配音工作台
            updated_rm = client.get(f"/api/remake/jobs/{rm_id}").json()
            assert updated_rm["linked_dub_id"] == dub_draft["dub_id"]
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]


