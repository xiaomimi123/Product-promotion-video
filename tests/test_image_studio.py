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

def test_zh_to_en_batch_aspect_snapping_and_ultra_tall_detail_auto_slicing(monkeypatch, tmp_path):
    """验证功能 2：1688/国内中文主图与详情图批量直转英文版（比例自动吸附、超长拼接详情条漫自动按留白分段、单子项独立参考图防串图与原图对比可访问）。"""
    from PIL import ImageDraw

    from drama_studio import config as ds_config
    from drama_studio import image_studio
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "IMAGE_STUDIO_DIR", tmp_path / "projects" / "image_studio_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(image_studio, "resolve_ego_browser_bin", lambda: "ego-browser.exe")

    # 1. 画幅吸附单测
    assert image_studio.snap_aspect_ratio_for_dimensions(800, 800) == "1:1"
    assert image_studio.snap_aspect_ratio_for_dimensions(750, 1000) == "3:4"
    assert image_studio.snap_aspect_ratio_for_dimensions(800, 1000) == "4:5"
    assert image_studio.snap_aspect_ratio_for_dimensions(750, 1334) == "9:16"
    assert image_studio.snap_aspect_ratio_for_dimensions(1600, 900) == "16:9"

    # 2. 构造 1 张 800x800 正方主图 + 1 张 600x2100 超长拼接 1688 详情长条图（带 3 段深色模块与白色分隔带）
    zh_main = tmp_path / "阿里主图01.jpg"
    Image.new("RGB", (800, 800), (245, 246, 250)).save(zh_main, format="JPEG", quality=92)

    zh_tall = tmp_path / "阿里长详情02.jpg"
    tall_canvas = Image.new("RGB", (600, 2100), (255, 255, 255))
    draw = ImageDraw.Draw(tall_canvas)
    for band_y, col in ((40, (35, 95, 210)), (760, (210, 85, 45)), (1480, (40, 165, 95))):
        draw.rectangle([40, band_y, 560, band_y + 560], fill=col)
    tall_canvas.save(zh_tall, format="JPEG", quality=92)

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    orig_img_start = image_studio.image_studio_worker.start
    orig_img_trigger = image_studio.image_studio_worker.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.start = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.trigger = lambda: None  # type: ignore[method-assign]

    try:
        with TestClient(app) as client:
            _register_and_login(client, "admin_zhen", "pass1234", "管理员")
            r_post = client.post(
                "/api/image-studio/jobs",
                data={
                    "studio_mode": "zh_to_en",
                    "product_name": "Mini Knight Figurines",
                    "size_spec": "高约 2.8cm",
                    "selling_points": "Brand: KnightCraft; 树脂摆件译为 Resin Collectible Figurine",
                    "aspect_ratio": "auto",
                    "resolution": "2K",
                    "unit_system": "dual",
                    "clean_watermarks": "true",
                },
                files=[
                    ("zh_images", ("阿里主图01.jpg", zh_main.read_bytes(), "image/jpeg")),
                    ("zh_images", ("阿里长详情02.jpg", zh_tall.read_bytes(), "image/jpeg")),
                ],
            )
            assert r_post.status_code == 200, r_post.text
            job = r_post.json()
            jid = job["job_id"]
            assert job["studio_mode"] == "zh_to_en"
            assert job["target_language"] == "en"
            assert job["clean_watermarks"] is True
            assert job["unit_system"] == "dual"
            items = job["items"]
            # 1 张正方主图 + 超长条漫自动切出 3 段 => 共 3~4 张子项
            assert len(items) >= 3
            assert items[0]["aspect_ratio"] == "1:1"
            assert items[0]["was_sliced"] is False
            assert any(it["was_sliced"] is True and it["aspect_ratio"] in ("3:4", "4:5", "1:1") for it in items[1:])

            # 校验提示词包含原地英文化、公英制双标与去 1688 水印指令，且每张图拥有独立原图与独立 Flow 参考图
            seen_flow_refs: set[str] = set()
            for it in items:
                assert it["category"] == "zh_to_en"
                assert "ZERO remaining Chinese characters" in it["prompt"]
                assert "1688" in it["prompt"]
                assert "KnightCraft" in it["prompt"]
                assert it["source_rel"] and it["flow_ref_rel"]
                seen_flow_refs.add(it["flow_ref_rel"])
                # 前端「对比原图」弹窗直接访问该 URL，必须 200 可读取
                r_src = client.get(f"/image-studio-files/{jid}/{it['source_rel']}")
                assert r_src.status_code == 200 and len(r_src.content) > 1000
            assert len(seen_flow_refs) == len(items)

            # 3. 校验 run_image_studio_job 生成的 flow_run_spec.json 中每个子项均携带各自独立的 reference_images，彻底杜绝多图串品
            captured_spec: dict = {}

            class FakeZhEnPopen:
                def __init__(self, cmd, **kwargs):
                    self.returncode = 0
                    root = image_studio.image_studio_job_dir(jid)
                    spec = json.loads((root / "flow_run_spec.json").read_text(encoding="utf-8"))
                    captured_spec.update(spec)
                    results = {}
                    for spec_it in spec["items"]:
                        out_p = Path(spec_it["output_abs"])
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        Image.new("RGB", (1536, 2048), (250, 252, 255)).save(out_p, format="JPEG", quality=90)
                        results[spec_it["item_id"]] = {
                            "status": "done",
                            "output_path": out_p.as_posix(),
                            "width": 1536,
                            "height": 2048,
                            "error": "",
                        }
                    (root / "flow_progress.json").write_text(
                        json.dumps(
                            {
                                "phase": "done",
                                "project_url": "https://flow.google.com/project/mock-zhen-01",
                                "message": "已完成中文图批量转英文版",
                                "results": results,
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

            monkeypatch.setattr(image_studio.subprocess, "Popen", FakeZhEnPopen)
            finished = image_studio.run_image_studio_job(jid)
            assert finished["status"] == "done"
            assert finished["items_done"] == len(items)
            per_item_refs = [tuple(si["reference_images"]) for si in captured_spec["items"]]
            assert all(len(r) == 1 for r in per_item_refs)
            assert len(set(per_item_refs)) == len(items), "每张中文图必须绑定各自唯一的参考图文件，严禁多图复用同一参考图"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
        image_studio.image_studio_worker.start = orig_img_start  # type: ignore[method-assign]
        image_studio.image_studio_worker.trigger = orig_img_trigger  # type: ignore[method-assign]


def test_image_studio_circuit_breaker_fair_round_robin_express_and_eta(monkeypatch, tmp_path):
    """验证产品生图大队列 3 大保护机制：
    1) 12 张长条切分单动态自适应放宽超时（>900s）；
    2) ≤2 张极速小单优先 + 多员工一人一单公平轮转（防止大户连提多单堵死其他员工）；
    3) Google Flow 触发登录/验证码时自动熔断暂停整个生图队列保护后续排队单，且支持一键恢复并自动续跑受阻单。
    """
    from drama_studio import config as ds_config
    from drama_studio import image_studio
    from drama_studio.remake_store import create_session, init_remake_db, register_user
    from drama_studio.remake_worker import worker_manager

    monkeypatch.setattr(ds_config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(ds_config, "REMAKE_JOBS_DIR", tmp_path / "projects" / "remake_jobs")
    monkeypatch.setattr(ds_config, "IMAGE_STUDIO_DIR", tmp_path / "projects" / "image_studio_jobs")
    monkeypatch.setattr(ds_config, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(ds_config, "LEGACY_PRODUCTS_DIR", tmp_path / "legacy_products")
    monkeypatch.setattr(ds_config, "IMAGE_STUDIO_JOB_TIMEOUT_SEC", 900)
    monkeypatch.setattr(image_studio, "resolve_ego_browser_bin", lambda: "ego-browser.exe")

    # 1. 校验动态超时按待生成张数自适应放大（12 张分段图 = 180 + 12*135 = 1800s > 900s）
    assert image_studio.compute_image_job_timeout_sec(1) == 900
    assert image_studio.compute_image_job_timeout_sec(12) == 1800

    init_remake_db()
    user_a = register_user("emp_a", "pass1234", "员工A", role="admin")
    user_b = register_user("emp_b", "pass1234", "员工B", role="member")
    user_c = register_user("emp_c", "pass1234", "员工C", role="member")
    tok_a = create_session(user_a["user_id"])

    ref_img = tmp_path / "prod.jpg"
    Image.new("RGB", (600, 600), (240, 245, 255)).save(ref_img, format="JPEG")

    orig_start = worker_manager.start
    orig_trigger = worker_manager.trigger
    orig_img_start = image_studio.image_studio_worker.start
    orig_img_trigger = image_studio.image_studio_worker.trigger
    worker_manager.start = lambda: None  # type: ignore[method-assign]
    worker_manager.trigger = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.start = lambda: None  # type: ignore[method-assign]
    image_studio.image_studio_worker.trigger = lambda: None  # type: ignore[method-assign]

    try:
        # 模拟员工 A 刚刚跑完上一单 A1，随后又连续排队 A2、A3 两个 5 项全套大单（每单 6 张）
        a1 = image_studio.create_image_studio_job(
            ref_img,
            owner_user_id=user_a["user_id"],
            submitter="员工A",
            product_name="A1_已完单",
            categories=["main", "intro", "dimensions", "scenarios", "sku"],
        )
        image_studio.update_image_studio_job(a1["job_id"], status="done")

        a2 = image_studio.create_image_studio_job(
            ref_img,
            owner_user_id=user_a["user_id"],
            submitter="员工A",
            product_name="A2_大单1",
            categories=["main", "intro", "dimensions", "scenarios", "sku"],
        )
        a3 = image_studio.create_image_studio_job(
            ref_img,
            owner_user_id=user_a["user_id"],
            submitter="员工A",
            product_name="A3_大单2",
            categories=["main", "intro", "dimensions", "scenarios", "sku"],
        )
        # 员工 B 随后提交 1 个标准套图 B1（6 张）
        b1 = image_studio.create_image_studio_job(
            ref_img,
            owner_user_id=user_b["user_id"],
            submitter="员工B",
            product_name="B1_轮转单",
            categories=["main", "intro", "dimensions", "scenarios", "sku"],
        )
        # 员工 C 最后提交 1 张极速白底主图 C1（仅 1 张 -> 小单优先）
        c1 = image_studio.create_image_studio_job(
            ref_img,
            owner_user_id=user_c["user_id"],
            submitter="员工C",
            product_name="C1_单张白底",
            categories=["main"],
        )

        with TestClient(app) as client:
            client.cookies.set("remake_session", tok_a)

            # 2. 校验排队预计时长与优先级排序：C1（1张小单优先）排第 1 -> B1（员工公平轮转）排第 2 -> A2 排第 3 -> A3 排第 4
            r_list = client.get("/api/image-studio/jobs")
            assert r_list.status_code == 200
            by_id = {x["job_id"]: x for x in r_list.json()}
            assert by_id[c1["job_id"]]["is_express"] is True
            assert by_id[c1["job_id"]]["queue_jobs_ahead"] == 0
            assert by_id[b1["job_id"]]["queue_jobs_ahead"] == 1
            assert by_id[b1["job_id"]]["images_ahead"] == 1
            assert by_id[a2["job_id"]]["queue_jobs_ahead"] == 2
            assert by_id[a2["job_id"]]["images_ahead"] == 1 + by_id[b1["job_id"]]["items_total"]
            assert by_id[a3["job_id"]]["queue_jobs_ahead"] == 3
            assert by_id[a3["job_id"]]["eta_minutes"] >= 5

            # 3. 模拟 C1 在运行时遇到 Google Flow 人机验证（phase = needs_login）-> 自动触发全局队列熔断保护
            class FakeCaptchaPopen:
                def __init__(self, cmd, **kwargs):
                    self.returncode = 0
                    root = image_studio.image_studio_job_dir(c1["job_id"])
                    (root / "flow_progress.json").write_text(
                        json.dumps(
                            {
                                "phase": "needs_login",
                                "message": "Google Flow 触发人机验证，请在 Ego Lite 手动完成验证。",
                                "results": {},
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )

                def poll(self):
                    return 0

                def communicate(self, timeout=15):
                    return ("", "")

                def kill(self):
                    pass

            monkeypatch.setattr(image_studio.subprocess, "Popen", FakeCaptchaPopen)
            first_claimed = image_studio.claim_next_image_studio_job()
            assert first_claimed is not None and first_claimed["job_id"] == c1["job_id"]
            res_c1 = image_studio.run_image_studio_job(c1["job_id"])
            assert res_c1["status"] == "needs_login"

            # 熔断生效：后续 B1 / A2 / A3 全部被安全保护在 queued，claim_next_image_studio_job 立即返回 None 绝不连环撞墙
            st_paused = client.get("/api/image-studio/status").json()
            assert st_paused["queue_paused"] is True
            assert st_paused["blocked_job_id"] == c1["job_id"]
            assert st_paused["queued_count"] == 3
            assert image_studio.claim_next_image_studio_job() is None

            # 4. 完成验证后点击「一键恢复生图队列」-> 自动解除熔断并将 C1 自动放回 queued，按 C1 -> B1 -> A2 -> A3 依次出队
            r_resume = client.post("/api/image-studio/queue/resume")
            assert r_resume.status_code == 200
            resumed_data = r_resume.json()
            assert resumed_data["queue_paused"] is False
            assert c1["job_id"] in resumed_data["requeued_job_ids"]

            c_again = image_studio.claim_next_image_studio_job()
            assert c_again is not None and c_again["job_id"] == c1["job_id"]
            image_studio.update_image_studio_job(c1["job_id"], status="done")

            # C1 跑完后（last_owner = C，在此之前 A1 刚跑过但现在有 B 与 A 等待，按入队或轮转验证 B1 与 A2 正常出队）
            next_1 = image_studio.claim_next_image_studio_job()
            assert next_1 is not None and next_1["job_id"] in (a2["job_id"], b1["job_id"])
            image_studio.update_image_studio_job(next_1["job_id"], status="done")

            # 若刚跑完的是 A2（员工A），下一单必须公平轮转给员工 B 的 B1（绝不能让 A3 继续插在 B1 前面）！
            next_2 = image_studio.claim_next_image_studio_job()
            assert next_2 is not None
            if next_1["job_id"] == a2["job_id"]:
                assert next_2["job_id"] == b1["job_id"], "员工A刚跑完一单后必须轮转给等待中的员工B，不能被A3连霸"
    finally:
        worker_manager.start = orig_start  # type: ignore[method-assign]
        worker_manager.trigger = orig_trigger  # type: ignore[method-assign]
        image_studio.image_studio_worker.start = orig_img_start  # type: ignore[method-assign]
        image_studio.image_studio_worker.trigger = orig_img_trigger  # type: ignore[method-assign]


