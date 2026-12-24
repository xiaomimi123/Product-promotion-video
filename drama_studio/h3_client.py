"""副机 MiniMax H3 视频生成网关客户端（内网优先、公网兜底、支持 i2v/t2v/r2v 异步轮询与自动挂靠）。"""

from __future__ import annotations

import base64
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from drama_studio import config
from drama_studio.models import CandidateClip, Shot, StoryboardProject
from drama_studio.storage import attach_candidate_clip, load_project, resolve_project_file


class H3ConfigError(RuntimeError):
    """未配置 H3_API_KEY 或网关不可达时抛出。"""


# 画质档位预设（宽高均已对齐 32 的倍数；按项目 9:16 或 16:9 自动适配方向）
H3_PRESETS: dict[str, dict[str, Any]] = {
    "draft": {
        "label": "极速试跑 (480p Turbo 4步 · ~36s)",
        "portrait": (480, 864),
        "landscape": (864, 480),
        "ref_max_size": 864,
        "use_turbo": True,
        "steps": 4,
        "speed_lora": "dmad",
        "default_frames": 73,
    },
    "hd": {
        "label": "高清终稿 (736×1280 25步精绘)",
        "portrait": (736, 1280),
        "landscape": (1280, 736),
        "ref_max_size": 1280,
        "use_turbo": False,
        "steps": 25,
        "speed_lora": "",
        "default_frames": 124,
    },
    "fhd": {
        "label": "超清精绘 (864×1536 25步)",
        "portrait": (864, 1536),
        "landscape": (1536, 864),
        "ref_max_size": 1536,
        "use_turbo": False,
        "steps": 25,
        "speed_lora": "",
        "default_frames": 124,
    },
}


def align_dim_32(value: int) -> int:
    """按 H3 网关规范向下对齐到 32 的倍数（范围 64~2048）。"""
    clamped = max(64, min(2048, int(value)))
    return max(64, (clamped // 32) * 32)


def align_frames_grid(frames: int) -> int:
    """按 H3 网关规范向上对齐到 17k + 5 网格（5/22/39/56/73/90/107/124...，上限 481）。"""
    f = max(5, min(481, int(frames)))
    rem = (f - 5) % 17
    if rem == 0:
        return f
    aligned = f + (17 - rem)
    return min(481, aligned)


def _encode_binary_file(path: Path) -> dict[str, str]:
    raw = path.read_bytes()
    return {
        "filename": path.name,
        "data_base64": base64.b64encode(raw).decode("ascii"),
    }


def _encode_image_file(path: Path) -> dict[str, str]:
    return _encode_binary_file(path)


class MiniMaxH3Client:
    """MiniMax H3 远程生成网关同步客户端。"""

    def __init__(
        self,
        primary_url: str | None = None,
        fallback_url: str | None = None,
        api_key: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.primary_url = (primary_url if primary_url is not None else config.H3_API_BASE_URL).rstrip("/")
        self.fallback_url = (fallback_url if fallback_url is not None else config.H3_API_FALLBACK_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else config.H3_API_KEY
        self._injected_client = http_client

    def is_configured(self) -> bool:
        return bool(self.api_key and (self.primary_url or self.fallback_url))

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise H3ConfigError("尚未配置 H3_API_KEY，请在 .env 中填入副机 MiniMax H3 网关密钥。")
        return {"X-API-Key": self.api_key}

    def _client(self, timeout: float = 60.0) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        return httpx.Client(timeout=timeout)

    def _should_close(self) -> bool:
        return self._injected_client is None

    def pick_active_base_url(self) -> tuple[str, dict[str, Any]]:
        """优先探测内网网关，不通时自动回退公网 HTTPS 网关。"""
        candidates: list[tuple[str, str]] = []
        if self.primary_url:
            candidates.append(("内网", self.primary_url))
        if self.fallback_url and self.fallback_url != self.primary_url:
            candidates.append(("公网", self.fallback_url))

        errors: list[str] = []
        client = self._client(timeout=4.0)
        try:
            for label, base in candidates:
                t0 = time.perf_counter()
                try:
                    resp = client.get(f"{base}/health", timeout=4.0)
                    if resp.status_code == 200:
                        health = resp.json()
                        health["route"] = label
                        health["base_url"] = base
                        health["latency_ms"] = round((time.perf_counter() - t0) * 1000)
                        return base, health
                    errors.append(f"{label} HTTP {resp.status_code}")
                except Exception as exc:
                    errors.append(f"{label} {type(exc).__name__}")
        finally:
            if self._should_close():
                client.close()

        raise H3ConfigError(f"无法连接副机 MiniMax H3 网关（{'; '.join(errors)}）。请确认副机服务已启动。")

    def probe_status(self) -> dict[str, Any]:
        """探测网关在线状态、当前排队数与服务端能力。"""
        base, health = self.pick_active_base_url()
        caps: dict[str, Any] = {}
        auth_ok = False
        if self.api_key:
            client = self._client(timeout=10.0)
            try:
                r = client.get(f"{base}/capabilities", headers=self._headers(), timeout=10.0)
                if r.status_code == 200:
                    caps = r.json()
                    auth_ok = True
            finally:
                if self._should_close():
                    client.close()
        return {
            "configured": self.is_configured(),
            "online": True,
            "auth_ok": auth_ok,
            "route": health.get("route", ""),
            "base_url": base,
            "latency_ms": health.get("latency_ms", 0),
            "queue_pending": health.get("queue_pending", 0),
            "queue_running": health.get("queue_running", 0),
            "modes": caps.get("modes", []),
            "frame_grid": caps.get("frame_grid", []),
            "presets": {k: v["label"] for k, v in H3_PRESETS.items()},
        }

    def build_shot_payload(
        self,
        project: StoryboardProject,
        shot: Shot,
        mode: str = "i2v",
        preset: str = "hd",
        total_frames: int | None = None,
        width: int | None = None,
        height: int | None = None,
        seed: int = 0,
        prompt_override: str = "",
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """根据分镜数据与画质预设构造严格符合 H3 网关协议的请求体。"""
        if mode not in ("i2v", "t2v", "r2v"):
            raise ValueError(f"单镜生成仅支持 i2v / t2v / r2v，收到: {mode}")

        pconf = H3_PRESETS.get(preset, H3_PRESETS["hd"])
        is_landscape = project.aspect_ratio == "16:9"
        default_w, default_h = pconf["landscape"] if is_landscape else pconf["portrait"]

        final_w = align_dim_32(width or default_w)
        final_h = align_dim_32(height or default_h)
        final_frames = align_frames_grid(total_frames or pconf["default_frames"])

        # 选定提示词
        if prompt_override.strip():
            prompt = prompt_override.strip()
        elif mode == "i2v":
            prompt = (shot.i2v_prompt or shot.t2v_prompt or shot.visual_description).strip()
        else:
            prompt = (shot.t2v_prompt or shot.i2v_prompt or shot.visual_description).strip()

        if not prompt:
            raise ValueError(f"分镜 {shot.shot_id} 的提示词为空，请先填写运镜/视频提示词。")

        payload: dict[str, Any] = {
            "prompt": prompt,
            "width": final_w,
            "height": final_h,
            "total_frames": final_frames,
            "frame_rate": 24,
            "ref_max_size": int(pconf["ref_max_size"]),
            "seed": max(0, int(seed)),
        }

        if mode in ("i2v", "t2v"):
            use_turbo = bool(pconf["use_turbo"])
            payload["use_turbo"] = use_turbo
            if not use_turbo:
                payload["steps"] = int(pconf["steps"])
        elif mode == "r2v":
            if pconf.get("speed_lora"):
                payload["speed_lora"] = pconf["speed_lora"]
            else:
                payload["steps"] = int(pconf["steps"])

        # 准备参考图
        if mode == "i2v":
            ff_path = resolve_project_file(project.project_id, shot.first_frame_image)
            if ff_path is None:
                raise ValueError(
                    f"分镜 {shot.shot_id} 没有首帧图，无法使用 i2v 模式。请先上传首帧图或改用 t2v 模式。"
                )
            payload["reference_images"] = [_encode_image_file(ff_path)]
        elif mode == "r2v":
            ref_paths: list[Path] = []
            seen: set[Path] = set()
            # 优先收集分镜引用的资产图（如 Blender 3D 罐 + 角色图），再兜底首帧图
            asset_map = {a.id: a for a in project.assets}
            for aid in shot.asset_refs:
                asset = asset_map.get(aid)
                if asset and asset.image_path:
                    ap = resolve_project_file(project.project_id, asset.image_path)
                    if ap is not None and ap not in seen:
                        ref_paths.append(ap)
                        seen.add(ap)
            if shot.first_frame_image:
                fp = resolve_project_file(project.project_id, shot.first_frame_image)
                if fp is not None and fp not in seen:
                    ref_paths.append(fp)
                    seen.add(fp)
            if not ref_paths:
                raise ValueError(f"分镜 {shot.shot_id} 既无绑定资产图也无首帧图，无法使用 r2v 模式。")
            payload["reference_images"] = [_encode_image_file(p) for p in ref_paths[:9]]

        meta = {
            "mode": mode,
            "preset": preset,
            "width": final_w,
            "height": final_h,
            "total_frames": final_frames,
            "steps": pconf["steps"],
            "use_turbo": pconf["use_turbo"],
        }
        return mode, payload, meta

    def generate_for_shot(
        self,
        project_id: str,
        shot_id: str,
        mode: str = "i2v",
        preset: str = "hd",
        total_frames: int | None = None,
        width: int | None = None,
        height: int | None = None,
        seed: int = 0,
        prompt_override: str = "",
        wait_step_sec: int = 60,
        max_wait_sec: int = 1800,
        on_progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """向副机 H3 提交单镜任务、等待生成完毕、下载 MP4 并自动挂靠到分镜候选列表中。"""
        project = load_project(project_id)
        shot = next((s for s in project.shots if s.shot_id == shot_id), None)
        if shot is None:
            raise ValueError(f"找不到分镜: {shot_id}")

        mode, payload, meta = self.build_shot_payload(
            project=project,
            shot=shot,
            mode=mode,
            preset=preset,
            total_frames=total_frames,
            width=width,
            height=height,
            seed=seed,
            prompt_override=prompt_override,
        )

        base, health = self.pick_active_base_url()
        headers = self._headers()
        if on_progress:
            on_progress(
                f"已连通副机({health.get('route')})，正在提交 {shot_id} [{mode} · {meta['width']}x{meta['height']} · {meta['total_frames']}帧]..."
            )

        t0 = time.perf_counter()
        client = self._client(timeout=max(75.0, float(wait_step_sec) + 20.0))
        try:
            sub = client.post(f"{base}/generate/{mode}", headers=headers, json=payload, timeout=60.0)
            if sub.status_code != 200:
                raise RuntimeError(f"副机 H3 提交失败 (HTTP {sub.status_code}): {sub.text[:300]}")
            sub_data = sub.json()
            job_id = sub_data["job_id"]

            if on_progress:
                q_n = health.get("queue_pending", 0) + health.get("queue_running", 0)
                q_tip = f"（当前队列 {q_n} 个任务）" if q_n else ""
                on_progress(f"副机已接单 job={job_id}{q_tip}，正在生成 {shot_id}...")

            deadline = time.time() + max_wait_sec
            job_info: dict[str, Any] = {}
            poll_errors = 0
            while time.time() < deadline:
                try:
                    poll = client.get(
                        f"{base}/jobs/{job_id}",
                        params={"wait": max(1, min(120, int(wait_step_sec)))},
                        headers=headers,
                        timeout=max(75.0, float(wait_step_sec) + 20.0),
                    )
                    if poll.status_code >= 500:
                        poll_errors += 1
                        if poll_errors > 6:
                            poll.raise_for_status()
                        if on_progress:
                            on_progress(
                                f"副机轮询偶发 HTTP {poll.status_code}（第 {poll_errors} 次），5s 后继续等待 {shot_id}..."
                            )
                        time.sleep(5)
                        continue
                    poll.raise_for_status()
                    poll_errors = 0
                    job_info = poll.json()
                except httpx.TransportError as exc:
                    poll_errors += 1
                    if poll_errors > 6:
                        raise
                    if on_progress:
                        on_progress(
                            f"副机轮询网络抖动 {type(exc).__name__}（第 {poll_errors} 次），5s 后重试..."
                        )
                    time.sleep(5)
                    continue
                status = job_info.get("status")
                elapsed = int(time.perf_counter() - t0)
                if on_progress:
                    on_progress(
                        f"副机生成 {shot_id} 中：status={status} · 已耗时 {elapsed}s (job={job_id})"
                    )
                if status in ("done", "error"):
                    break

            if job_info.get("status") != "done":
                err_msg = job_info.get("error") or f"任务超时或未完成（status={job_info.get('status')}）"
                raise RuntimeError(f"副机 H3 生成失败 (job={job_id}): {err_msg}")

            if on_progress:
                on_progress(f"{shot_id} 生成完成，正在从副机下载视频并自动挂靠...")

            dl = client.get(f"{base}/jobs/{job_id}/video", headers=headers, timeout=300.0)
            dl.raise_for_status()
            video_bytes = dl.content
        finally:
            if self._should_close():
                client.close()

        with tempfile.NamedTemporaryFile(prefix=f"h3_{shot_id}_", suffix=".mp4", delete=False) as tf:
            tf.write(video_bytes)
            tmp_path = Path(tf.name)

        try:
            preset_tag = "Turbo" if meta["use_turbo"] else f"{meta['steps']}步"
            label = f"H3 {mode} {meta['width']}x{meta['height']} {preset_tag}"
            candidate: CandidateClip = attach_candidate_clip(project_id, shot_id, tmp_path, label=label)
        finally:
            tmp_path.unlink(missing_ok=True)

        elapsed_total = round(time.perf_counter() - t0, 1)
        return {
            "job_id": job_id,
            "shot_id": shot_id,
            "elapsed_sec": elapsed_total,
            "route": health.get("route", ""),
            "preset": preset,
            "candidate": candidate.model_dump(),
        }

    def _submit_poll_download(
        self,
        mode: str,
        payload: dict[str, Any],
        label: str,
        wait_step_sec: int = 15,
        max_wait_sec: int = 1800,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[str, bytes, dict[str, Any], float]:
        """向副机提交任意模式生成任务，容错轮询直至完成并下载结果文件字节流。"""
        base, health = self.pick_active_base_url()
        headers = self._headers()
        if on_progress:
            on_progress(f"已连通副机({health.get('route')})，正在提交 {label} [{mode}]...")

        t0 = time.perf_counter()
        client = self._client(timeout=max(75.0, float(wait_step_sec) + 20.0))
        try:
            sub = client.post(f"{base}/generate/{mode}", headers=headers, json=payload, timeout=120.0)
            if sub.status_code != 200:
                raise RuntimeError(f"副机 H3 提交 {mode} 失败 (HTTP {sub.status_code}): {sub.text[:300]}")
            job_id = sub.json()["job_id"]

            if on_progress:
                q_n = health.get("queue_pending", 0) + health.get("queue_running", 0)
                q_tip = f"（副机当前队列 {q_n}）" if q_n else ""
                on_progress(f"副机已接单 job={job_id}{q_tip}，正在生成 {label}...")

            deadline = time.time() + max_wait_sec
            job_info: dict[str, Any] = {}
            poll_errors = 0
            while time.time() < deadline:
                try:
                    poll = client.get(
                        f"{base}/jobs/{job_id}",
                        params={"wait": max(1, min(120, int(wait_step_sec)))},
                        headers=headers,
                        timeout=max(75.0, float(wait_step_sec) + 20.0),
                    )
                    if poll.status_code >= 500:
                        poll_errors += 1
                        if poll_errors > 8:
                            poll.raise_for_status()
                        if on_progress:
                            on_progress(
                                f"副机轮询偶发 HTTP {poll.status_code}（第 {poll_errors} 次），5s 后重试 {label}..."
                            )
                        time.sleep(5)
                        continue
                    poll.raise_for_status()
                    poll_errors = 0
                    job_info = poll.json()
                except httpx.TransportError as exc:
                    poll_errors += 1
                    if poll_errors > 8:
                        raise
                    if on_progress:
                        on_progress(
                            f"副机轮询网络抖动 {type(exc).__name__}（第 {poll_errors} 次），5s 后重试..."
                        )
                    time.sleep(5)
                    continue

                status = job_info.get("status")
                elapsed = int(time.perf_counter() - t0)
                if on_progress:
                    on_progress(f"副机生成 {label} 中：status={status}，已耗时 {elapsed}s (job={job_id})")
                if status in ("done", "error"):
                    break

            if job_info.get("status") != "done":
                err_msg = job_info.get("error") or f"任务超时或未完成（status={job_info.get('status')}）"
                raise RuntimeError(f"副机 H3 {mode} 生成失败 (job={job_id}): {err_msg}")

            if on_progress:
                on_progress(f"{label} 生成完成，正在下载结果文件...")

            dl = client.get(f"{base}/jobs/{job_id}/video", headers=headers, timeout=300.0)
            dl.raise_for_status()
            return job_id, dl.content, health, round(time.perf_counter() - t0, 1)
        finally:
            if self._should_close():
                client.close()

    def generate_rv2v(
        self,
        source_video: Path,
        reference_images: list[Path],
        prompt: str,
        output_path: Path,
        width: int = 736,
        height: int = 1280,
        total_frames: int = 73,
        frame_rate: int = 24,
        ref_max_size: int = 1280,
        steps: int = 25,
        seed: int = 0,
        wait_step_sec: int = 15,
        max_wait_sec: int = 1800,
        on_progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """调用副机 /api/v1/generate/rv2v（强制 25 步 HD，不开 Turbo）并写入 output_path。
        当 reference_images 为空（空镜/产品出画镜）时，自动路由到副机原生 /api/v1/generate/v2v（零参考图，防止空镜脑补出产品）。
        """
        if not source_video.exists():
            raise FileNotFoundError(f"找不到 rv2v 源视频: {source_video}")
        if not prompt.strip():
            raise ValueError("rv2v 提示词不能为空。")

        final_w = align_dim_32(width)
        final_h = align_dim_32(height)
        final_frames = align_frames_grid(total_frames)

        use_v2v = len(reference_images) == 0
        payload: dict[str, Any] = {
            "prompt": prompt.strip(),
            "source_video": _encode_binary_file(source_video),
            "width": final_w,
            "height": final_h,
            "total_frames": final_frames,
            "frame_rate": int(frame_rate),
            "steps": max(15, int(steps)),
            "seed": max(0, int(seed)),
        }
        if not use_v2v:
            payload["reference_images"] = [_encode_image_file(p) for p in reference_images[:9]]
            payload["ref_max_size"] = int(ref_max_size)

        gen_mode = "v2v" if use_v2v else "rv2v"
        job_id, data, health, elapsed = self._submit_poll_download(
            mode=gen_mode,
            payload=payload,
            label=output_path.stem,
            wait_step_sec=wait_step_sec,
            max_wait_sec=max_wait_sec,
            on_progress=on_progress,
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_suffix(output_path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(output_path)
        return {
            "job_id": job_id,
            "mode": gen_mode,
            "output_path": str(output_path),
            "width": final_w,
            "height": final_h,
            "total_frames": final_frames,
            "elapsed_sec": elapsed,
            "route": health.get("route", ""),
        }

    def generate_t2i(
        self,
        prompt: str,
        output_path: Path,
        width: int = 1024,
        height: int = 1024,
        steps: int = 9,
        cfg: float = 1.0,
        seed: int = 0,
        wait_step_sec: int = 10,
        max_wait_sec: int = 300,
        on_progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """调用副机 /api/v1/generate/t2i 生成纯浅灰棚拍底去重主角/宠物定妆照。"""
        if not prompt.strip():
            raise ValueError("t2i 提示词不能为空。")

        payload: dict[str, Any] = {
            "prompt": prompt.strip(),
            "width": align_dim_32(width),
            "height": align_dim_32(height),
            "steps": max(1, int(steps)),
            "cfg": float(cfg),
            "seed": max(0, int(seed)),
        }

        job_id, data, health, elapsed = self._submit_poll_download(
            mode="t2i",
            payload=payload,
            label=output_path.stem,
            wait_step_sec=wait_step_sec,
            max_wait_sec=max_wait_sec,
            on_progress=on_progress,
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_suffix(output_path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(output_path)
        return {
            "job_id": job_id,
            "output_path": str(output_path),
            "elapsed_sec": elapsed,
            "route": health.get("route", ""),
        }


@dataclass
class H3WorkerNode:
    """局域网多卡并发池中的单个 H3 算力节点。"""

    node_id: str
    name: str
    client: MiniMaxH3Client


def build_h3_worker_nodes(raw: str | None = None) -> list[H3WorkerNode]:
    """根据配置构建 H3 算力节点列表（支持单机/多机并发）。"""
    specs = config.parse_h3_workers(raw)
    nodes: list[H3WorkerNode] = []
    for item in specs:
        nodes.append(
            H3WorkerNode(
                node_id=item["node_id"],
                name=item["name"],
                client=MiniMaxH3Client(
                    primary_url=item["base_url"],
                    fallback_url=item["fallback_url"],
                    api_key=item["api_key"],
                ),
            )
        )
    return nodes


def probe_h3_cluster(nodes: list[H3WorkerNode] | None = None) -> dict[str, Any]:
    """并发探测所有已配置 H3 算力节点的在线状态、鉴权与当前队列。"""
    pool = nodes if nodes is not None else build_h3_worker_nodes()
    presets = {k: v["label"] for k, v in H3_PRESETS.items()}
    if not pool:
        return {
            "configured": False,
            "online": False,
            "auth_ok": False,
            "nodes_total": 0,
            "nodes_online": 0,
            "queue_pending": 0,
            "queue_running": 0,
            "nodes": [],
            "presets": presets,
            "error": "尚未配置 H3 算力节点。",
        }

    def _probe_one(node: H3WorkerNode) -> dict[str, Any]:
        if not node.client.is_configured():
            return {
                "node_id": node.node_id,
                "name": node.name,
                "base_url": node.client.primary_url or node.client.fallback_url,
                "configured": False,
                "online": False,
                "auth_ok": False,
                "latency_ms": 0,
                "queue_pending": 0,
                "queue_running": 0,
                "modes": [],
                "error": "未配置密钥或地址",
            }
        try:
            st = node.client.probe_status()
            return {
                "node_id": node.node_id,
                "name": node.name,
                "base_url": st.get("base_url", node.client.primary_url),
                "route": st.get("route", ""),
                "configured": True,
                "online": bool(st.get("online")),
                "auth_ok": bool(st.get("auth_ok")),
                "latency_ms": int(st.get("latency_ms", 0)),
                "queue_pending": int(st.get("queue_pending", 0)),
                "queue_running": int(st.get("queue_running", 0)),
                "modes": st.get("modes", []),
                "error": "" if st.get("auth_ok") else "鉴权未通过",
            }
        except Exception as exc:
            return {
                "node_id": node.node_id,
                "name": node.name,
                "base_url": node.client.primary_url or node.client.fallback_url,
                "configured": True,
                "online": False,
                "auth_ok": False,
                "latency_ms": 0,
                "queue_pending": 0,
                "queue_running": 0,
                "modes": [],
                "error": str(exc),
            }

    with ThreadPoolExecutor(max_workers=min(8, len(pool))) as ex:
        results = list(ex.map(_probe_one, pool))

    online_nodes = [r for r in results if r["online"] and r["auth_ok"]]
    first_online = online_nodes[0] if online_nodes else (next((r for r in results if r["online"]), None))
    return {
        "configured": any(r["configured"] for r in results),
        "online": len(online_nodes) > 0,
        "auth_ok": len(online_nodes) > 0,
        "route": first_online.get("route", "") if first_online else "",
        "base_url": first_online.get("base_url", "") if first_online else "",
        "latency_ms": first_online.get("latency_ms", 0) if first_online else 0,
        "nodes_total": len(results),
        "nodes_online": len(online_nodes),
        "queue_pending": sum(r["queue_pending"] for r in online_nodes),
        "queue_running": sum(r["queue_running"] for r in online_nodes),
        "modes": first_online.get("modes", []) if first_online else [],
        "nodes": results,
        "presets": presets,
    }
