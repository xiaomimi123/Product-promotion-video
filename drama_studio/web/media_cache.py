"""Web 媒体与静态资源极速缓存层：HTTP 强缓存/ETag 304、产品库 WebP 缩略图与视频首帧 JPEG 海报磁盘缓存。"""

from __future__ import annotations

import re
import subprocess
import threading
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, Response

_THUMB_LOCKS_GUARD = threading.Lock()
_THUMB_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(key: str) -> threading.Lock:
    with _THUMB_LOCKS_GUARD:
        lock = _THUMB_LOCKS.get(key)
        if lock is None:
            if len(_THUMB_LOCKS) > 512:
                _THUMB_LOCKS.clear()
            lock = threading.Lock()
            _THUMB_LOCKS[key] = lock
        return lock


def make_file_etag(st_mtime_ns: int, st_size: int) -> str:
    return f'"{st_mtime_ns:x}-{st_size:x}"'


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    clean_target = etag[2:] if etag.startswith("W/") else etag
    for part in raw.split(","):
        cand = part.strip()
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == clean_target:
            return True
    return False


_EXT_MEDIA_TYPES: dict[str, str] = {
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
}


def cached_file_response(
    request: Request,
    target: Path,
    *,
    immutable: bool = False,
    max_age: int = 86400,
    media_type: str | None = None,
    download_name: str = "",
) -> Response:
    """带浏览器本地磁盘强缓存、ETag 304 短路与原生 HTTP Range 206 流式分片的文件响应。"""
    resolved_media_type = media_type or _EXT_MEDIA_TYPES.get(target.suffix.lower())
    if download_name:
        return FileResponse(str(target), media_type=resolved_media_type, filename=download_name)

    st = target.stat()
    etag = make_file_etag(st.st_mtime_ns, st.st_size)
    has_ver_param = bool(request.query_params.get("v") or request.query_params.get("t"))
    if immutable or has_ver_param:
        cache_ctrl = "public, max-age=31536000, immutable"
    else:
        cache_ctrl = f"private, max-age={max(0, int(max_age))}"

    # 非 Range 分片请求命中 ETag 时直接 0 字节 304 返回，免除磁盘读取传输
    if not request.headers.get("range") and _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(
            status_code=304,
            headers={
                "ETag": etag,
                "Cache-Control": cache_ctrl,
            },
        )

    return FileResponse(
        str(target),
        media_type=resolved_media_type,
        headers={
            "Cache-Control": cache_ctrl,
            "ETag": etag,
        },
    )


def ensure_product_thumbnail(src_image: Path, *, max_side: int = 280) -> Path:
    """为产品库大图按需生成并持久化 ~15KB 的 280px WebP 缩略图（比 1.7MB 原图小约 100 倍）。"""
    if not src_image.is_file():
        return src_image
    try:
        st = src_image.stat()
    except OSError:
        return src_image

    thumbs_dir = src_image.parent / ".thumbs"
    safe_stem = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "_", src_image.stem)[:64] or "prod"
    dest = thumbs_dir / f"{safe_stem}_{st.st_mtime_ns:x}_{max_side}.webp"
    if dest.is_file() and dest.stat().st_size > 64:
        return dest

    lock = _get_path_lock(str(dest))
    with lock:
        if dest.is_file() and dest.stat().st_size > 64:
            return dest
        try:
            from PIL import Image, ImageOps

            thumbs_dir.mkdir(parents=True, exist_ok=True)
            with Image.open(src_image) as im:
                im = ImageOps.exif_transpose(im)
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                tmp = dest.with_suffix(".tmp.webp")
                im.save(tmp, format="WEBP", quality=82, method=4)
                tmp.replace(dest)
            prefix = f"{safe_stem}_"
            for old in thumbs_dir.glob(f"{prefix}*.webp"):
                if old != dest:
                    old.unlink(missing_ok=True)
            return dest
        except Exception:
            return src_image


def ensure_video_poster(
    video_path: Path,
    poster_dir: Path,
    key: str,
    *,
    width: int = 360,
) -> Path | None:
    """从 MP4/MOV 视频毫秒级抽取 ~22KB 首帧海报 JPEG 并落盘缓存（固定文件名 + mtime 校验，兼容运行中进程零重启直读）。"""
    if not video_path.is_file():
        return None
    try:
        v_st = video_path.stat()
    except OSError:
        return None

    safe_key = re.sub(r"[^a-zA-Z0-9_-]+", "_", key)[:48] or "poster"
    dest = poster_dir / f"{safe_key}.jpg"
    if dest.is_file():
        try:
            d_st = dest.stat()
            if d_st.st_size > 200 and d_st.st_mtime_ns >= v_st.st_mtime_ns:
                return dest
        except OSError:
            pass

    lock = _get_path_lock(str(dest))
    with lock:
        if dest.is_file():
            try:
                d_st = dest.stat()
                if d_st.st_size > 200 and d_st.st_mtime_ns >= v_st.st_mtime_ns:
                    return dest
            except OSError:
                pass
        poster_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp.jpg")
        vf = f"scale='min({int(width)},iw)':-2"
        for seek_sec in ("0.25", "0.05", "0.00"):
            cmd = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                seek_sec,
                "-threads",
                "2",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                vf,
                "-q:v",
                "5",
                str(tmp),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
            if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 200:
                tmp.replace(dest)
                return dest
        tmp.unlink(missing_ok=True)
        return None
