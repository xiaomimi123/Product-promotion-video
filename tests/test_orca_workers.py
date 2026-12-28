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
