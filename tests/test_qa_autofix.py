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


def test_feedback_dedup_and_upstream_risk_brief(monkeypatch, tmp_path):
    """验证成片问题反馈去重防护（防同一作品重复刷屏计数）与上游提单风险自动注入质检简报。"""
    from drama_studio import config as ds_config
    from drama_studio import remake_qa
    from drama_studio.remake_store import (
        create_remake_job,
        get_remake_feedback,
        save_feedback_diagnosis,
        update_remake_job,
    )
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "remake_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]

    ref_mp4 = tmp_path / "ref_qa_risk.mp4"
    _make_two_scene_reference_video(ref_mp4)
    # 构造一张极端宽幅海报图（600x200）模拟不规范拼图/海报图
    prod_png = tmp_path / "prod_poster.png"
    Image.new("RGB", (600, 200), (200, 120, 60)).save(prod_png)

    try:
        with TestClient(app) as client:
            _register_and_login(client, "qa_dedup_emp", "pass1234", "质检测试员")
            me = client.get("/api/remake/info").json()["user"]
            job = create_remake_job(
                ref_mp4,
                prod_png,
                title="风险检测单",
                submitter="质检测试员",
                mode="remix",
                note="狗狗换成藏獒，拍摄角度是在落地窗前，飞碟球换蓝色",
                owner_user_id=me["user_id"],
                product_size_spec="",
            )
            jid = job["job_id"]
            update_remake_job(jid, status="done")

            # 1. 首次提交反馈成功
            r1 = client.post(
                "/api/remake/feedbacks",
                json={
                    "job_id": jid,
                    "issue_tags": ["产品忽大忽小 / 比例失真"],
                    "user_description": "1到3秒飞碟球变大",
                    "affected_shots": "1-3秒",
                },
            )
            assert r1.status_code == 200, r1.text
            fid1 = r1.json()["feedback_id"]

            # 2. 该作品仍在 queued_qa 中，再次重复提交必须被拦截（HTTP 400）
            r_dup_active = client.post(
                "/api/remake/feedbacks",
                json={
                    "job_id": jid,
                    "issue_tags": ["产品忽大忽小 / 比例失真"],
                    "user_description": "1到3秒飞碟球变大",
                },
            )
            assert r_dup_active.status_code == 400
            assert "正在质检排查中" in r_dup_active.json()["detail"]

            # 3. 验证取证包自动写入了上游输入风险（尺寸留空 + 改拍摄角度/落地窗前 + 大型犬种 + 极端宽高比）
            remake_qa.build_feedback_evidence_pack(fid1)
            job_root = remake_job_dir(jid)
            brief_txt = (job_root / "feedback" / fid1 / "qa_brief.md").read_text(encoding="utf-8")
            assert "系统自动识别的上游输入隐患" in brief_txt
            assert "产品真实尺寸锚点留空" in brief_txt
            assert "改拍摄角度" in brief_txt
            assert "大型/巨型犬种" in brief_txt

            qa_prompt = remake_qa.build_feedback_qa_prompt(get_remake_feedback(fid1), job, job_root)
            assert "客观归因铁律" in qa_prompt

            # 4. 完结该单后，30 分钟内提交完全相同的标签与描述仍拦截；提交不同问题则放行
            save_feedback_diagnosis(
                fid1,
                category="user_note_overload",
                summary="备注含改机位与跨体型犬种",
                is_user_prompt_issue=True,
                needs_code_fix=False,
            )
            r_dup_recent = client.post(
                "/api/remake/feedbacks",
                json={
                    "job_id": jid,
                    "issue_tags": ["产品忽大忽小 / 比例失真"],
                    "user_description": "1到3秒飞碟球变大",
                },
            )
            assert r_dup_recent.status_code == 400
            assert "30 分钟内" in r_dup_recent.json()["detail"]

            r_new_issue = client.post(
                "/api/remake/feedbacks",
                json={
                    "job_id": jid,
                    "issue_tags": ["音画 / 声音问题"],
                    "user_description": "第5秒出现轻微杂音",
                },
            )
            assert r_new_issue.status_code == 200
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
