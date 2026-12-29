"""一键同步前端版本号、ES 模块防缓存参数 (?v=X.Y.Z) 与前端更新日志 (version.json)。

无论是修改前端页面，还是仅修改后端/提示词/自动修复工单，均执行本脚本将本次更新同步推送至前端更新日志：
    uv run --no-sync python scripts/bump_frontend_version.py --version 1.25.1 --title "更新标题" --change "改动点1" --change "改动点2"
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "drama_studio" / "web" / "static"


def bump_frontend_version(new_ver: str, title: str, changes: list[str], date_str: str = "") -> dict[str, object]:
    if not re.fullmatch(r"\d+\.\d+\.\d+", new_ver):
        raise ValueError(f"版本号必须符合 SemVer (X.Y.Z)，收到: {new_ver}")
    clean_title = title.strip()
    clean_changes = [c.strip() for c in changes if c.strip()]
    if not clean_title or not clean_changes:
        raise ValueError("必须提供非空的 --title 与至少一条 --change 更新说明。")

    ver_path = STATIC_DIR / "version.json"
    data = json.loads(ver_path.read_text(encoding="utf-8"))
    today = date_str.strip() or datetime.now().strftime("%Y-%m-%d")
    releases = list(data.get("releases") or [])
    releases = [r for r in releases if r.get("version") != new_ver]
    releases.insert(
        0,
        {
            "version": new_ver,
            "date": today,
            "title": clean_title,
            "changes": clean_changes,
        },
    )
    data["version"] = new_ver
    data["updated_at"] = today
    data["releases"] = releases
    ver_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 1. 更新 remake.html 与 index.html
    remake_html = STATIC_DIR / "remake.html"
    rh = remake_html.read_text(encoding="utf-8")
    rh = re.sub(r"(/static/remake\.css\?v=)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", rh)
    rh = re.sub(r"(/static/js/main\.js\?v=)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", rh)
    rh = re.sub(r"(版本 v)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", rh)
    rh = re.sub(r"(当前已加载：v)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", rh)
    remake_html.write_text(rh, encoding="utf-8")

    index_html = STATIC_DIR / "index.html"
    ih = index_html.read_text(encoding="utf-8")
    ih = re.sub(r"(/static/styles\.css\?v=)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", ih)
    ih = re.sub(r"(/static/app\.js\?v=)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", ih)
    ih = re.sub(r'(id="btnStudioVersion"[^>]*>v)\d+\.\d+\.\d+', rf"\g<1>{new_ver}", ih)
    ih = re.sub(r"(当前已加载：v)\d+\.\d+\.\d+", rf"\g<1>{new_ver}", ih)
    index_html.write_text(ih, encoding="utf-8")

    # 2. 更新 app.js 与 static/js/*.js 的 FRONTEND_VERSION 及相对 ES Module 导入 ?v=
    app_js = STATIC_DIR / "app.js"
    aj = app_js.read_text(encoding="utf-8")
    aj = re.sub(r'(FRONTEND_VERSION\s*=\s*")\d+\.\d+\.\d+(")', rf"\g<1>{new_ver}\2", aj)
    app_js.write_text(aj, encoding="utf-8")

    updated_modules = 0
    for js_file in sorted((STATIC_DIR / "js").glob("*.js")):
        txt = js_file.read_text(encoding="utf-8")
        next_txt = re.sub(r'(FRONTEND_VERSION\s*=\s*")\d+\.\d+\.\d+(")', rf"\g<1>{new_ver}\2", txt)
        next_txt = re.sub(r'(\.js\?v=)\d+\.\d+\.\d+', rf"\g<1>{new_ver}", next_txt)
        if next_txt != txt:
            js_file.write_text(next_txt, encoding="utf-8")
            updated_modules += 1

    return {"version": new_ver, "date": today, "updated_modules": updated_modules}


def main() -> None:
    parser = argparse.ArgumentParser(description="一键升级前端版本号并推送至前端更新日志 (version.json)")
    parser.add_argument("--version", required=True, help="新版本号，例如 1.25.1")
    parser.add_argument("--title", required=True, help="本次更新的一句话标题")
    parser.add_argument("--change", action="append", default=[], help="更新详情条目（可多次传入 --change）")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认当天）")
    args = parser.parse_args()
    res = bump_frontend_version(args.version, args.title, args.change, date_str=args.date)
    print(json.dumps({"ok": True, **res}, ensure_ascii=False))


if __name__ == "__main__":
    main()
