"""定期清理 ComfyUI / genapi 过期临时输入输出缓存（默认保留最近 7 天，绝不删除近 24 小时活跃文件）。"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

DEFAULT_DIRS = [
    r"D:\Comfy-Desktop\ComfyUI-Shared\input",
    r"D:\Comfy-Desktop\ComfyUI-Shared\output",
]


def cleanup_dirs(dirs: list[Path], keep_days: int = 7, dry_run: bool = False) -> tuple[int, int]:
    safe_days = max(1, int(keep_days))
    cutoff = time.time() - safe_days * 86400
    removed_files = 0
    reclaimed_bytes = 0

    for folder in dirs:
        if not folder.exists() or not folder.is_dir():
            continue
        for item in folder.iterdir():
            if not item.is_file():
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                continue
            size = st.st_size
            if dry_run:
                removed_files += 1
                reclaimed_bytes += size
                continue
            try:
                item.unlink()
                removed_files += 1
                reclaimed_bytes += size
            except OSError:
                # 正在被占用或无权限的活跃文件直接跳过
                continue
    return removed_files, reclaimed_bytes


def main() -> None:
    parser = argparse.ArgumentParser(description="清理 ComfyUI 过期缓存文件")
    parser.add_argument("--days", type=int, default=7, help="保留最近 N 天文件（默认 7，最低 1）")
    parser.add_argument("--dirs", nargs="*", default=DEFAULT_DIRS, help="待清理目录列表")
    parser.add_argument("--dry-run", action="store_true", help="仅演练统计不实际删除")
    args = parser.parse_args()

    targets = [Path(d) for d in args.dirs]
    count, total_bytes = cleanup_dirs(targets, keep_days=args.days, dry_run=args.dry_run)
    mb = total_bytes / (1024 * 1024)
    mode = "[DRY-RUN] " if args.dry_run else ""
    print(f"{mode}Cleaned {count} files older than {max(1, args.days)} days, reclaimed {mb:.1f} MB.")


if __name__ == "__main__":
    main()
