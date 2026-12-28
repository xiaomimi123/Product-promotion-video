"""命令行入口（供用户与 AI Agent 直接调用）。"""

from __future__ import annotations

from pathlib import Path
import typer
from rich.console import Console
from rich.table import Table

from drama_studio import config
from drama_studio.analyzer import ingest_reference_video
from drama_studio.demo import create_demo_project
from drama_studio.dubbing import (
    DubScriptPayload,
    mark_dubbing_script_failed,
    release_dubbing_worker_if_external,
    save_dubbing_script,
)
from drama_studio.h3_client import H3ConfigError, MiniMaxH3Client, probe_h3_cluster
from drama_studio.remake_agent import release_worker_for_job_if_external
from drama_studio.remake_autofix import (
    dispatch_autofix_batch,
    get_autofix_status,
    release_autofix_worker_if_external,
    safe_restart_workbench,
)
from drama_studio.remake_qa import (
    dispatch_qa_for_feedback,
    release_qa_worker_if_external,
)
from drama_studio.remake_store import (
    FEEDBACK_CATEGORY_LABELS,
    RemakePlan,
    cleanup_expired_sessions,
    cleanup_old_remake_intermediates,
    finish_autofix_run,
    get_feedback_stats,
    get_lan_ip,
    get_remake_feedback,
    get_remake_job,
    list_remake_feedbacks,
    list_remake_jobs,
    mark_feedback_failed,
    mark_feedback_fixed,
    mark_remake_job_failed,
    remake_job_dir,
    save_feedback_diagnosis,
    save_remake_plan,
)
from drama_studio.remake_worker import (
    dispatch_remake_agent_analysis,
    preprocess_remake_job,
    recomposite_remake_job,
    run_remake_render_job,
)
from drama_studio.renderer import render_project
from drama_studio.sfx_gen import ensure_builtin_audio_library
from drama_studio.storage import (
    attach_candidate_clip,
    attach_shot_audio,
    create_project,
    list_projects,
    load_project,
)
from drama_studio.tts import TTSConfigError, list_tts_providers, synthesize_project_audio

app = typer.Typer(help="AI 短剧带货创业广告人机协同流水线 CLI")
console = Console()


@app.command("init")
def cmd_init(
    title: str = typer.Option(..., "--title", "-t", help="项目标题"),
    project_id: str = typer.Option("", "--id", help="自定义目录 slug（留空自动生成）"),
    mode: str = typer.Option("original", "--mode", help="original | reference_remake"),
    aspect: str = typer.Option("9:16", "--aspect", help="9:16 | 16:9"),
    brief: str = typer.Option("", "--brief", help="产品/创业卖点简介"),
) -> None:
    """新建一个空短剧广告项目。"""
    ensure_builtin_audio_library()
    proj = create_project(
        title=title,
        project_id=project_id or None,
        mode=mode,
        aspect_ratio=aspect,
        product_brief=brief,
    )
    console.print(f"[green]已创建项目:[/green] {proj.project_id} ({proj.title})")


@app.command("list")
def cmd_list() -> None:
    """列出本地所有短剧项目。"""
    items = list_projects()
    if not items:
        console.print("[yellow]当前 projects/ 下还没有项目。可运行 drama-studio demo 生成示例。[/yellow]")
        return
    table = Table(title="短剧项目列表")
    table.add_column("项目 ID", style="cyan")
    table.add_column("标题")
    table.add_column("模式")
    table.add_column("分镜进度")
    table.add_column("最近成片")
    for p in items:
        table.add_row(
            p["project_id"],
            p["title"],
            p["mode"],
            f"片段 {p['clips_ready']}/{p['shot_count']} · 音轨 {p['audio_ready']}/{p['shot_count']}",
            p["last_output_video"] or "-",
        )
    console.print(table)


@app.command("ingest")
def cmd_ingest(
    project_id: str = typer.Argument(..., help="项目 ID"),
    video: Path = typer.Argument(..., exists=True, help="爆款参考视频 MP4 路径"),
    url: str = typer.Option("", "--url", help="可选来源链接记录"),
    skip_asr: bool = typer.Option(False, "--skip-asr", help="跳过本地 Whisper 语音转写"),
) -> None:
    """导入参考视频：自动物理切镜、抽关键帧、生成总览接触表与本地转写台词。"""
    console.print(f"[cyan]开始拉片预处理:[/cyan] {video} -> {project_id}")
    ref = ingest_reference_video(project_id, video, source_url=url, skip_asr=skip_asr)
    console.print(
        f"[green]拉片预处理完成！[/green] 检测到 {len(ref.shots)} 个镜头，"
        f"接触表: {ref.contact_sheet}，总时长 {ref.duration_sec:.2f}s"
    )


@app.command("attach-clip")
def cmd_attach_clip(
    project_id: str = typer.Argument(...),
    shot_id: str = typer.Argument(...),
    file: Path = typer.Argument(..., exists=True),
    label: str = typer.Option("", "--label"),
) -> None:
    """把生成的视频片段或产品素材挂靠到指定分镜。"""
    c = attach_candidate_clip(project_id, shot_id, file, label=label)
    console.print(f"[green]已挂靠片段[/green] {shot_id} -> {c.file_path} ({c.duration_sec:.2f}s)")


@app.command("attach-audio")
def cmd_attach_audio(
    project_id: str = typer.Argument(...),
    shot_id: str = typer.Argument(...),
    file: Path = typer.Argument(..., exists=True),
) -> None:
    """为指定分镜挂靠外部配音音频。"""
    rel, dur = attach_shot_audio(project_id, shot_id, file)
    console.print(f"[green]已挂靠配音[/green] {shot_id} -> {rel} ({dur:.2f}s)")


@app.command("tts")
def cmd_tts(
    project_id: str = typer.Argument(...),
    provider: str = typer.Option("", "--provider", help="minimax | doubao | fish_audio"),
    overwrite: bool = typer.Option(False, "--overwrite", help="是否覆盖已有配音"),
) -> None:
    """调用已配置的商业高情感 TTS 批量生成分镜配音。"""
    try:
        res = synthesize_project_audio(project_id, provider=provider or None, overwrite=overwrite)
        console.print(f"[green]TTS 配音完成:[/green] {res}")
    except TTSConfigError as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        raise typer.Exit(code=1)


@app.command("tts-status")
def cmd_tts_status() -> None:
    """查看商业 TTS 适配器配置状态。"""
    for p in list_tts_providers():
        state = "[green]已就绪[/green]" if p["configured"] else f"[yellow]缺少: {', '.join(p['missing_env'])}[/yellow]"
        console.print(f"- {p['id']:12s} | {p['name']} | {state}")


@app.command("h3-status")
def cmd_h3_status() -> None:
    """探测所有已配置 MiniMax H3 算力节点的在线状态、延迟与当前排队数。"""
    st = probe_h3_cluster()
    nodes = st.get("nodes") or []
    if not nodes:
        console.print("[yellow]尚未配置任何 MiniMax H3 算力节点，请检查 .env。[/yellow]")
        raise typer.Exit(code=1)
    color = "green" if st["nodes_online"] == st["nodes_total"] else ("yellow" if st["nodes_online"] > 0 else "red")
    console.print(
        f"[{color}]MiniMax H3 算力集群：{st['nodes_online']}/{st['nodes_total']} 台在线[/{color}]"
        f"（运行中 {st['queue_running']} / 排队中 {st['queue_pending']}）"
    )
    for n in nodes:
        if n["online"] and n["auth_ok"]:
            console.print(
                f"  [green]●[/green] {n['name']} | {n['base_url']} | {n['latency_ms']}ms | "
                f"队列 {n['queue_running']}运行/{n['queue_pending']}排队"
            )
        else:
            console.print(
                f"  [red]○[/red] {n['name']} | {n['base_url']} | 离线/异常: {n.get('error') or '不可达'}"
            )
    if st["nodes_online"] == 0:
        raise typer.Exit(code=1)


@app.command("h3-gen")
def cmd_h3_gen(
    project_id: str = typer.Argument(..., help="项目 ID"),
    shot_id: str = typer.Argument(..., help="分镜 ID，如 S01"),
    mode: str = typer.Option("i2v", "--mode", "-m", help="i2v | t2v | r2v"),
    preset: str = typer.Option("hd", "--preset", "-p", help="draft(极速480p) | hd(736x1280 25步) | fhd(864x1536 25步)"),
    frames: int = typer.Option(0, "--frames", "-f", help="帧数（留 0 用预设默认值，自动对齐 17k+5）"),
    seed: int = typer.Option(0, "--seed", help="随机种子"),
) -> None:
    """向副机 MiniMax H3 发起单镜视频生成，完成后自动下载并挂靠到分镜候选列表。"""
    client = MiniMaxH3Client()
    try:
        res = client.generate_for_shot(
            project_id=project_id,
            shot_id=shot_id,
            mode=mode,
            preset=preset,
            total_frames=frames or None,
            seed=seed,
            on_progress=lambda msg: console.print(f"[cyan]{msg}[/cyan]"),
        )
        cand = res["candidate"]
        console.print(
            f"[green]副机 H3 生成完成并已自动挂靠！[/green]\n"
            f"  分镜: {shot_id} | 耗时: {res['elapsed_sec']}s | job_id: {res['job_id']}\n"
            f"  片段: {cand['file_path']} ({cand['width']}x{cand['height']}@{cand['fps']}fps, {cand['duration_sec']}s)"
        )
    except Exception as exc:
        console.print(f"[red]生成失败:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command("render")
def cmd_render(
    project_id: str = typer.Argument(...),
    allow_placeholder: bool = typer.Option(False, "--allow-placeholder", help="未传视频的镜头允许用首帧图微推镜占位"),
    output: str = typer.Option("", "--output", "-o", help="自定义输出文件名"),
) -> None:
    """执行 FFmpeg 全自动剪辑，输出最终成片 MP4。"""
    console.print(f"[cyan]开始 FFmpeg 自动剪辑成片:[/cyan] {project_id}")
    res = render_project(
        project_id,
        allow_placeholder=allow_placeholder,
        output_name=output or None,
    )
    console.print(
        f"[green]成片导出成功！[/green]\n"
        f"  文件: {res['output_path']}\n"
        f"  规格: {res['width']}x{res['height']} @ {res['fps']}fps | 时长 {res['duration_sec']:.2f}s"
    )


@app.command("demo")
def cmd_demo(
    project_id: str = typer.Option("demo_coffee_twist", "--id", help="示例项目 ID"),
    render: bool = typer.Option(True, "--render/--no-render", help="创建后立即执行 FFmpeg 渲染验证"),
) -> None:
    """一键生成完整反转带货 Demo 工程（含模拟片段、首帧图、资产卡与音轨）并验证出片。"""
    proj = create_demo_project(project_id=project_id, overwrite=True)
    console.print(f"[green]已创建完整示例工程:[/green] {proj.project_id}（共 {len(proj.shots)} 镜）")
    if render:
        res = render_project(proj.project_id)
        console.print(
            f"[green]Demo 成片已生成:[/green] {res['output_path']} ({res['duration_sec']:.2f}s)"
        )


@app.command("remake-list")
def cmd_remake_list(
    status: str = typer.Option("", "--status", "-s", help="按状态筛选，如 waiting_analysis / queued_render / done"),
) -> None:
    """列出局域网复刻工作台的任务队列（供本机 AI 快速接单）。"""
    jobs = list_remake_jobs(status=status or None)
    if not jobs:
        console.print("[yellow]当前没有符合条件的局域网复刻任务。[/yellow]")
        return
    table = Table(title="局域网复刻任务列表")
    table.add_column("任务 ID", style="cyan")
    table.add_column("标题")
    table.add_column("提单人")
    table.add_column("模式")
    table.add_column("状态")
    table.add_column("进度 / 简报路径")
    for j in jobs:
        root = remake_job_dir(j["job_id"])
        info = j["progress_text"]
        if j["status"] == "waiting_analysis" and j["analysis_brief_rel"]:
            info = f"待分析 -> {root / j['analysis_brief_rel']}"
        table.add_row(
            j["job_id"],
            j["title"],
            j["submitter"],
            "去重二创" if j["mode"] == "remix" else "纯换品",
            j["status"],
            info,
        )
    console.print(table)


@app.command("remake-submit-plan")
def cmd_remake_submit_plan(
    job_id: str = typer.Argument(..., help="任务 ID，如 rm_20261212_..."),
    plan_file: Path | None = typer.Option(None, "--file", "-f", help="plan.json 路径（默认读取任务目录下的 plan.json）"),
) -> None:
    """校验本机 AI 写好的 plan.json，并把任务推入副机 H3 串行渲染队列。"""
    import json

    root = remake_job_dir(job_id)
    target = plan_file or (root / "plan.json")
    if not target.exists():
        console.print(f"[red]找不到提示词方案文件:[/red] {target}")
        raise typer.Exit(code=1)
    raw = json.loads(target.read_text(encoding="utf-8"))
    plan = RemakePlan.model_validate(raw)
    updated = save_remake_plan(job_id, plan, queue_render=True)
    release_worker_for_job_if_external(job_id)
    console.print(
        f"[green]方案校验通过并已进入副机渲染队列！[/green]\n"
        f"  任务: {updated['job_id']} ({updated['title']})\n"
        f"  镜头数: {updated['shots_total']} | 状态: {updated['status']}\n"
        f"  说明: 若工作台服务正在运行，后台 Worker 将在 2 秒内自动接单推给副机。"
    )


@app.command("remake-analyze")
def cmd_remake_analyze(
    job_id: str = typer.Argument(..., help="任务 ID"),
) -> None:
    """手动唤起本机 Orca 智能体对已切镜的复刻任务执行拉片写词并自动入队渲染。"""
    try:
        updated = dispatch_remake_agent_analysis(job_id)
        console.print(
            f"[green]已唤起本机 Orca 智能体！[/green]\n"
            f"  任务: {updated['job_id']} ({updated['title']})\n"
            f"  会话: {updated.get('agent_session_id') or '(已投递)'}\n"
            f"  状态: {updated['status']} · {updated['progress_text']}"
        )
    except Exception as exc:
        console.print(f"[red]唤起智能体失败:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command("remake-fail")
def cmd_remake_fail(
    job_id: str = typer.Argument(..., help="任务 ID"),
    reason: str = typer.Option(..., "--reason", "-r", help="失败原因"),
) -> None:
    """将复刻任务显式标记为失败并回显错误原因到前端工作台。"""
    updated = mark_remake_job_failed(job_id, reason)
    release_worker_for_job_if_external(job_id)
    console.print(f"[yellow]已标记任务失败:[/yellow] {updated['job_id']} -> {updated['error_text']}")


@app.command("remake-recomposite")
def cmd_remake_recomposite(
    job_id: str = typer.Argument(..., help="任务 ID"),
) -> None:
    """零显卡耗时重合成：基于已生成镜头与最新 plan.json 重新执行音频路由与双母版导出。"""
    try:
        res = recomposite_remake_job(job_id)
        console.print(
            f"[green]重合成完成并已更新成片库！[/green]\n"
            f"  任务: {res['job_id']} ({res['title']})\n"
            f"  纯净母版: {remake_job_dir(job_id) / res['output_clean_rel']}\n"
            f"  贴字终稿: {(remake_job_dir(job_id) / res['output_subtitled_rel']) if res['output_subtitled_rel'] else '未启用字幕'}"
        )
    except Exception as exc:
        console.print(f"[red]重合成失败:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command("remake-run")
def cmd_remake_run(
    job_id: str = typer.Argument(..., help="任务 ID"),
) -> None:
    """命令行同步执行单条复刻任务（若未切镜则先切镜，若已有 plan.json 则直接调副机渲染与合成）。"""
    job = get_remake_job(job_id)
    if job["status"] in ("queued_preprocess", "preprocessing", "failed") and not job["has_plan"]:
        res = preprocess_remake_job(job_id)
        console.print(f"[green]切镜完成，已进入待分析:[/green] {remake_job_dir(job_id) / res['analysis_brief_rel']}")
        return
    if not job["has_plan"]:
        console.print(f"[yellow]任务 {job_id} 尚无 plan.json，请先完成本机分析写词。[/yellow]")
        raise typer.Exit(code=1)
    res = run_remake_render_job(job_id)
    console.print(
        f"[green]成片已上架前端工作台！[/green]\n"
        f"  纯净母版: {remake_job_dir(job_id) / res['output_clean_rel']}\n"
        f"  贴字终稿: {(remake_job_dir(job_id) / res['output_subtitled_rel']) if res['output_subtitled_rel'] else '未启用字幕'}"
    )


@app.command("remake-feedback-list")
def cmd_remake_feedback_list(
    status: str | None = typer.Option(None, "--status", "-s", help="按状态筛选：queued_qa / investigating / resolved / failed"),
    needs_code_fix: bool = typer.Option(False, "--needs-code-fix", help="仅列出需要工程/接单提示词修复的系统侧问题单"),
    unfixed_only: bool = typer.Option(False, "--unfixed-only", help="仅列出尚未修复的工单（配合 --needs-code-fix 供自动修复 Bot 巡检）"),
    fixed_only: bool = typer.Option(False, "--fixed-only", help="仅列出已修复的工单"),
) -> None:
    """查看成片问题反馈工单与 6 大归因统计（亦供后续自动修复 Bot 巡检）。"""
    is_fixed_filter: bool | None = None
    if unfixed_only and not fixed_only:
        is_fixed_filter = False
    elif fixed_only and not unfixed_only:
        is_fixed_filter = True
    items = list_remake_feedbacks(
        status=status,
        needs_code_fix=True if needs_code_fix else None,
        is_fixed=is_fixed_filter,
        limit=100,
    )
    stats = get_feedback_stats()
    console.print(
        f"[cyan]反馈总计 {stats['total']} 单[/cyan] | "
        f"待排查 {stats['by_status']['queued_qa']} | 排查中 {stats['by_status']['investigating']} | "
        f"已出报告 {stats['by_status']['resolved']} | 用户备注问题 {stats['user_prompt_issue_count']} | "
        f"待系统修复 {stats['pending_code_fix_count']} | 已修复 {stats['fixed_count']}"
    )
    if not items:
        console.print("[yellow]暂无符合条件的问题反馈。[/yellow]")
        return
    table = Table(title="成片问题反馈列表")
    table.add_column("反馈ID", style="cyan")
    table.add_column("关联任务")
    table.add_column("反馈人")
    table.add_column("状态", style="magenta")
    table.add_column("归因分类 / 修复状态")
    table.add_column("结论摘要")
    for it in items:
        cat_txt = it.get("root_cause_label") or it.get("root_cause_category") or "-"
        if it.get("is_fixed"):
            cm = f" {it['fix_commit']}" if it.get("fix_commit") else ""
            cat_txt = f"{cat_txt} [已修复{cm}]"
        elif it.get("needs_code_fix"):
            cat_txt = f"{cat_txt} [待修复]"
        table.add_row(
            it["feedback_id"],
            f"{it['job_id']} ({it['job_title'][:14]})",
            it["submitter"],
            it["status"],
            cat_txt,
            (it.get("fix_summary") or it.get("diagnosis_summary") or it.get("user_description") or "")[:40],
        )
    console.print(table)


@app.command("remake-feedback-fix")
def cmd_remake_feedback_fix(
    feedback_id: str = typer.Argument(..., help="反馈工单 ID，如 fb_20261224_..."),
    summary: str = typer.Option("", "--summary", "-m", help="已修复的内容说明（前端展示给员工与管理员）"),
    commit: str = typer.Option("", "--commit", "-c", help="对应 Git 提交号（选填，如 319a878）"),
    undo: bool = typer.Option(False, "--undo", help="撤销已修复标记，恢复为待修复状态"),
) -> None:
    """将反馈工单标记为「系统已修复」或撤销标记，前端问题反馈页同步高亮展示。"""
    updated = mark_feedback_fixed(
        feedback_id,
        fix_summary=summary,
        fix_commit=commit,
        is_fixed=not undo,
    )
    if updated["is_fixed"]:
        cm = f" (commit {updated['fix_commit']})" if updated.get("fix_commit") else ""
        console.print(
            f"[green]已标记为系统已修复！[/green]{cm}\n"
            f"  反馈单: {updated['feedback_id']} | 关联任务: {updated['job_id']}\n"
            f"  修复说明: {updated['fix_summary']}"
        )
    else:
        console.print(f"[yellow]已撤销修复标记，恢复为待修复状态:[/yellow] {updated['feedback_id']}")


@app.command("remake-feedback-report")
def cmd_remake_feedback_report(
    feedback_id: str = typer.Argument(..., help="反馈工单 ID，如 fb_20261223_..."),
    file: Path | None = typer.Option(None, "--file", "-f", help="诊断 JSON 文件路径（推荐，避免 PowerShell 转义）"),
    category: str = typer.Option("unknown", "--category", "-c", help="归因分类枚举"),
    summary: str = typer.Option("", "--summary", help="直白中文核心结论"),
    evidence: str = typer.Option("", "--evidence", help="具体排查证据（哪镜/哪句备注/哪个字段）"),
    advice: str = typer.Option("", "--advice", help="下次改进建议"),
    confidence: str = typer.Option("high", "--confidence", help="置信度 high|medium|low"),
    user_prompt_issue: bool = typer.Option(False, "--user-prompt-issue/--no-user-prompt-issue", help="是否由用户备注过多/越界导致"),
    needs_code_fix: bool | None = typer.Option(None, "--needs-code-fix/--no-needs-code-fix", help="是否属于需系统/接单Prompt修复的缺陷"),
) -> None:
    """回写成片质检员的结构化诊断报告并推进反馈单为 resolved。"""
    import json

    if file is not None:
        if not file.exists():
            console.print(f"[red]找不到诊断 JSON 文件:[/red] {file}")
            raise typer.Exit(code=1)
        raw = json.loads(file.read_text(encoding="utf-8"))
        category = str(raw.get("category") or category)
        summary = str(raw.get("summary") or summary)
        evidence = str(raw.get("evidence") or evidence)
        advice = str(raw.get("advice") or advice)
        confidence = str(raw.get("confidence") or confidence)
        user_prompt_issue = bool(raw.get("is_user_prompt_issue", user_prompt_issue))
        if "needs_code_fix" in raw and raw["needs_code_fix"] is not None:
            needs_code_fix = bool(raw["needs_code_fix"])

    updated = save_feedback_diagnosis(
        feedback_id,
        category=category,
        is_user_prompt_issue=user_prompt_issue,
        summary=summary,
        evidence=evidence,
        advice=advice,
        confidence=confidence,
        needs_code_fix=needs_code_fix,
    )
    release_qa_worker_if_external(feedback_id)
    console.print(
        f"[green]质检诊断报告已回写成功！[/green]\n"
        f"  反馈单: {updated['feedback_id']} | 关联任务: {updated['job_id']}\n"
        f"  归因分类: {updated['root_cause_label']} ({updated['root_cause_category']})\n"
        f"  用户填词问题: {updated['is_user_prompt_issue']} | 需系统修复: {updated['needs_code_fix']}"
    )


@app.command("remake-feedback-fail")
def cmd_remake_feedback_fail(
    feedback_id: str = typer.Argument(..., help="反馈工单 ID"),
    reason: str = typer.Option(..., "--reason", "-r", help="失败原因"),
) -> None:
    """显式标记质检反馈排查失败并释放窗口。"""
    updated = mark_feedback_failed(feedback_id, reason)
    release_qa_worker_if_external(feedback_id)
    console.print(f"[yellow]已标记反馈排查失败:[/yellow] {updated['feedback_id']} -> {updated['error_text']}")


@app.command("remake-feedback-qa")
def cmd_remake_feedback_qa(
    feedback_id: str = typer.Argument(..., help="反馈工单 ID"),
) -> None:
    """手动触发「成片质检员」排查单条问题反馈。"""
    updated = dispatch_qa_for_feedback(feedback_id)
    console.print(
        f"[green]已唤起成片质检员！[/green]\n"
        f"  反馈单: {updated['feedback_id']} | 会话: {updated.get('qa_session_id') or '(已投递)'}"
    )


@app.command("remake-autofix-status")
def cmd_remake_autofix_status() -> None:
    """查看「自动修复运维员」配置、每日定时巡检状态、待修复工单数与最近执行记录。"""
    st = get_autofix_status()
    console.print(
        f"[cyan]自动修复运维员（{st['bot_name']}）[/cyan] | "
        f"启用: {st['enabled']} | 模型: {st['worker_model']} ({st['worker_effort'] or 'default'}) | "
        f"每日定时: {st['schedule_time'] or '仅手动'} | 上次定时日期: {st['last_scheduled_date'] or '-'}\n"
        f"  当前待系统修复工单: [bold]{st['pending_count']}[/bold] 单"
        + (f" ({', '.join(st['pending_feedback_ids'])})" if st["pending_feedback_ids"] else "")
        + f" | 工作区脏文件: {st['git_dirty_count']}"
    )
    runs = st.get("recent_runs") or []
    if not runs:
        console.print("[dim]暂无自动修复执行记录。[/dim]")
        return
    table = Table(title="最近自动修复批次")
    table.add_column("批次ID", style="cyan")
    table.add_column("触发方式")
    table.add_column("状态", style="magenta")
    table.add_column("目标/已修")
    table.add_column("提交号")
    table.add_column("摘要 / 报错")
    for r in runs:
        table.add_row(
            r["run_id"],
            r["trigger_source"],
            r["status"],
            f"{len(r.get('target_feedback_ids') or [])}/{len(r.get('fixed_feedback_ids') or [])}",
            r.get("commit_sha") or "-",
            (r.get("summary") or r.get("error_text") or "")[:48],
        )
    console.print(table)


@app.command("remake-autofix-run")
def cmd_remake_autofix_run(
    force: bool = typer.Option(False, "--force", help="忽略工作区存在未提交改动检查（慎用）"),
) -> None:
    """手动立即派发「自动修复运维员」批量处理全部待修复反馈工单。"""
    res = dispatch_autofix_batch(trigger_source="cli", force=force)
    if res is None:
        console.print("[green]当前没有待系统修复的反馈工单，无需启动修复。[/green]")
        return
    console.print(
        f"[green]已派发自动修复运维员！[/green]\n"
        f"  批次ID: {res['run_id']} | 会话: {res.get('session_id') or '(已投递)'}\n"
        f"  目标工单: {', '.join(res.get('target_feedback_ids') or [])}"
    )


@app.command("remake-autofix-finish")
def cmd_remake_autofix_finish(
    run_id: str = typer.Argument(..., help="自动修复批次 ID，如 af_20261225_..."),
    status: str = typer.Option(..., "--status", "-s", help="最终状态：succeeded | failed | skipped"),
    summary: str = typer.Option("", "--summary", "-m", help="批次修复总结"),
    commit: str = typer.Option("", "--commit", "-c", help="Git 短提交号"),
    fixed_ids: str = typer.Option("", "--fixed-ids", help="本次修复的 feedback_id 列表（逗号分隔）"),
    reason: str = typer.Option("", "--reason", "-r", help="失败或跳过原因"),
) -> None:
    """回写自动修复运维员批次结果并释放窗口。"""
    parsed_ids = [x.strip() for x in (fixed_ids or "").split(",") if x.strip()]
    updated = finish_autofix_run(
        run_id,
        status=status,
        summary=summary,
        commit_sha=commit,
        fixed_feedback_ids=parsed_ids,
        error_text=reason,
    )
    release_autofix_worker_if_external(run_id)
    console.print(
        f"[green]自动修复批次已回写:[/green] {updated['run_id']} -> {updated['status']}"
        + (f" (commit {updated['commit_sha']})" if updated.get("commit_sha") else "")
    )


@app.command("dubbing-submit-script")
def cmd_dubbing_submit_script(
    dub_id: str = typer.Argument(..., help="视频配音任务 ID，如 dub_20261228_..."),
    file: Path = typer.Option(..., "--file", "-f", help="AI 写好的英文对话脚本 JSON 文件路径"),
) -> None:
    """校验并回写 AI 配音脚本员生成的英文带货口播/对话脚本，并释放受管 Worker 窗口。"""
    import json

    if not file.exists():
        console.print(f"[red]找不到脚本 JSON 文件:[/red] {file}")
        raise typer.Exit(code=1)
    raw = json.loads(file.read_text(encoding="utf-8"))
    payload = DubScriptPayload.model_validate(raw)
    updated = save_dubbing_script(
        dub_id,
        lines=[ln.model_dump() for ln in payload.lines],
        bg_mode=payload.bg_mode,
        from_agent=True,
    )
    release_dubbing_worker_if_external(dub_id)
    console.print(
        f"[green]AI 配音脚本已回写成功！[/green]\n"
        f"  配音单: {updated['dub_id']} ({updated['title']}) | 共 {len(updated['lines'])} 句"
    )


@app.command("dubbing-fail-script")
def cmd_dubbing_fail_script(
    dub_id: str = typer.Argument(..., help="视频配音任务 ID"),
    reason: str = typer.Option(..., "--reason", "-r", help="失败原因"),
) -> None:
    """显式标记 AI 配音脚本生成失败并释放窗口。"""
    updated = mark_dubbing_script_failed(dub_id, reason)
    release_dubbing_worker_if_external(dub_id)
    console.print(f"[yellow]已标记配音脚本生成失败:[/yellow] {updated['dub_id']} -> {updated['script_error_text']}")


@app.command("remake-cleanup")
def cmd_remake_cleanup(
    days: int = typer.Option(7, "--days", "-d", help="仅清理已完成超过 N 天的历史任务中间切片（默认 7 天）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅统计预计可释放空间，不实际删除文件"),
) -> None:
    """无损清理历史已完成复刻任务的中间切片（source_shots / generated_shots / 单帧图），100% 保留最终双母版成片与质检拼图。"""
    exp_n = 0 if dry_run else cleanup_expired_sessions()
    res = cleanup_old_remake_intermediates(retention_days=max(1, int(days)), dry_run=dry_run)
    tag = "[预览模式 Dry-Run]" if dry_run else "[清理完成]"
    console.print(
        f"[green]{tag}[/green] 保留近 {res['retention_days']} 天中间切片 | "
        f"匹配历史已完成任务 {res['jobs_cleaned']} 单 | "
        f"{'预计释放' if dry_run else '已释放'} {res['files_removed']} 个中间文件（[bold]{res['mb_freed']} MB[/bold]）"
        + (f" | 清理过期会话 {exp_n} 条" if not dry_run else "")
    )


@app.command("remake-safe-restart")
def cmd_remake_safe_restart(
    port: int = typer.Option(8767, "--port", "-p", help="工作台端口，默认 8767"),
    wait_sec: int = typer.Option(180, "--wait-sec", "-w", help="最多等待队列空闲秒数，超时仍繁忙则跳过重启"),
) -> None:
    """等待 8767 队列完全空闲（0 活跃生成/分析/质检任务）后无损热重启并校验 200 健康。"""
    res = safe_restart_workbench(port=port, wait_sec=float(wait_sec))
    if not res.get("restarted"):
        console.print(f"[yellow]{res.get('reason')}[/yellow]")
        return
    if res.get("health_ok"):
        console.print(
            f"[green]8767 工作台无损热重启成功！[/green] "
            f"PID {res.get('old_pids')} -> {res.get('new_pids')} | 前端版本 v{res.get('version') or '?'}"
        )
    else:
        console.print(
            f"[red]8767 已触发重启但 20s 内健康检查未通过[/red] (old={res.get('old_pids')}, new={res.get('new_pids')})"
        )
        raise typer.Exit(code=1)


@app.command("smoke-web")
def cmd_smoke_web(
    port: int = typer.Option(8767, "--port", "-p", help="待验收的工作台端口，默认 8767"),
    skip_version_check: bool = typer.Option(False, "--skip-version-check", help="跳过页面版本号与本地 version.json 比对"),
) -> None:
    """使用本机 ego-browser 对 8767 工作台执行真浏览器全页签零报错冒烟验收（拦截 ReferenceError / console.error / >=400 请求）。"""
    import json
    import subprocess
    import tempfile
    from drama_studio.image_studio import resolve_ego_browser_bin
    from drama_studio.remake_store import create_session, delete_session, init_remake_db, list_users
    from drama_studio.web.app import SESSION_COOKIE_NAME, _load_frontend_version

    ego_bin = resolve_ego_browser_bin()
    if not ego_bin:
        console.print("[red]未找到本机 ego-browser（Ego Lite），无法执行真浏览器冒烟验收。[/red]")
        raise typer.Exit(code=1)

    init_remake_db()
    users = [u for u in list_users() if u.get("is_active", True)]
    chosen_user = next((u for u in users if u.get("role") == "admin"), users[0] if users else None)
    temp_token = create_session(chosen_user["user_id"], ttl_days=1) if chosen_user else ""
    expected_ver = "" if skip_version_check else str(_load_frontend_version().get("version") or "")
    runner_url = (config.ROOT_DIR / "scripts" / "smoke_check_8767.mjs").resolve().as_uri()

    try:
        with tempfile.TemporaryDirectory(prefix="smoke_8767_") as td:
            td_path = Path(td)
            spec_path = td_path / "smoke_spec.json"
            report_path = td_path / "smoke_report.json"
            entry_mjs = td_path / "run_smoke.mjs"

            spec_path.write_text(
                json.dumps(
                    {
                        "base_url": f"http://127.0.0.1:{int(port)}",
                        "report_path": str(report_path.resolve()),
                        "session_cookie_name": SESSION_COOKIE_NAME,
                        "session_token": temp_token,
                        "expected_version": expected_ver,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            spec_js = spec_path.resolve().as_posix()
            entry_mjs.write_text(
                f'import {{ runWorkbenchSmokeCheck }} from "{runner_url}";\n'
                f'const res = await runWorkbenchSmokeCheck("{spec_js}", {{ taskSpace }});\n'
                f"console.log(JSON.stringify(res));\n",
                encoding="utf-8",
            )
            entry_url = entry_mjs.resolve().as_uri()
            proc = subprocess.run(
                [ego_bin, "nodejs", "-e", f"await import('{entry_url}')"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                check=False,
            )
            if not report_path.exists():
                detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[:600]
                console.print(f"[red]真浏览器冒烟脚本未生成报告 (exit={proc.returncode}):[/red]\n{detail}")
                raise typer.Exit(code=1)

            report = json.loads(report_path.read_text(encoding="utf-8"))
            if not report.get("ok"):
                console.print("[bold red]8767 真浏览器冒烟验收失败！发现前端运行时或接口错误：[/bold red]")
                for key in ("version_mismatch", "pageErrors", "unhandledRejections", "consoleErrors", "resourceErrors", "badFetches"):
                    items = report.get(key) or []
                    for it in items:
                        console.print(f"  [red]-[/red] [{key}] {it}")
                raise typer.Exit(code=1)

            console.print(
                f"[bold green]8767 真浏览器全页签冒烟验收通过！[/bold green] "
                f"版本: {report.get('rendered_version')} | 已走查页签: {', '.join(report.get('visited_views') or [])} | 0 控制台/接口报错"
            )
    finally:
        if temp_token:
            try:
                delete_session(temp_token)
            except Exception:
                pass


@app.command("remake-intake")
def cmd_remake_intake(
    pause: bool = typer.Option(False, "--pause", help="暂停前端新任务接单"),
    resume: bool = typer.Option(False, "--resume", help="恢复前端新任务接单"),
    reason: str = typer.Option("", "--reason", "-r", help="暂停原因提示文案（暂停时可选）"),
) -> None:
    """查看、暂停或恢复前端复刻工作台的新任务接单开关（不影响已有队列渲染与成片下载）。"""
    from drama_studio.web.app import _load_intake_state, _save_intake_state

    if pause and resume:
        console.print("[red]--pause 与 --resume 不能同时指定。[/red]")
        raise typer.Exit(code=1)
    if pause:
        st = _save_intake_state(paused=True, reason=reason)
        console.print(f"[yellow]已暂停前端新任务接单[/yellow]\n  提示文案: {st['reason']}")
        return
    if resume:
        _save_intake_state(paused=False, reason="")
        console.print("[green]已恢复前端新任务接单！[/green]")
        return
    st = _load_intake_state()
    if st["paused"]:
        console.print(f"[yellow]当前状态: 已暂停接单[/yellow]\n  提示文案: {st['reason']}")
    else:
        console.print("[green]当前状态: 正常接单中[/green]")


def _pick_available_port(bind_host: str, preferred_port: int) -> int:
    """检测端口是否可用；若被占用则自动顺延寻找空闲端口，避免启动后浏览器误打到别的服务。"""
    import socket

    for candidate in (preferred_port, *range(max(preferred_port + 1, 8788), preferred_port + 50)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((bind_host, candidate))
                return candidate
            except OSError:
                continue
    return preferred_port


@app.command("serve")
def cmd_serve(
    host: str = typer.Option(config.HOST, "--host", help="监听地址（加 --lan 自动绑定 0.0.0.0）"),
    port: int = typer.Option(config.PORT, "--port", help="端口"),
    lan: bool = typer.Option(False, "--lan", help="局域网模式：自动监听 0.0.0.0 并输出同事可访问的内网网址"),
) -> None:
    """启动本地 / 局域网复刻工作台与短剧审查台。"""
    import uvicorn

    ensure_builtin_audio_library()
    bind_host = "0.0.0.0" if lan else host
    actual_port = _pick_available_port(bind_host, port)
    if actual_port != port:
        console.print(f"[yellow]端口 {port} 已被其他程序占用，已自动切换至空闲端口 {actual_port}[/yellow]")
    console.print(f"[bold green]启动极简复刻工作台:[/bold green] http://127.0.0.1:{actual_port}")
    if bind_host == "0.0.0.0":
        lan_ip = get_lan_ip()
        console.print(f"[bold cyan]局域网同事访问地址:[/bold cyan] http://{lan_ip}:{actual_port}")
    console.print(f"[dim]原 AI 短剧审查工作台路径:[/dim] http://127.0.0.1:{actual_port}/studio")
    uvicorn.run("drama_studio.web.app:app", host=bind_host, port=actual_port, reload=False)


if __name__ == "__main__":
    app()
