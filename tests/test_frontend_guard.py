"""前端硬门禁测试（秒级执行）：
1. 版本号单源强一致性（version.json / remake.html / index.html / JS FRONTEND_VERSION / CHANGELOG.md）；
2. 零依赖前端静态扫描（scripts/check_frontend_static.mjs）：JS 语法、ES Module 导出/导入与 ?v= 防缓存参数、未定义裸函数调用、HTML 与 JS 间 DOM ID 完整性。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from drama_studio import config


def test_frontend_version_consistency():
    """强制校验前端所有 HTML/JS 版本引用与 version.json 单源完全一致（防止升级漏改缓存参数）。"""
    static_dir = config.ROOT_DIR / "drama_studio" / "web" / "static"
    v_info = json.loads((static_dir / "version.json").read_text(encoding="utf-8"))
    ver = v_info["version"]
    assert re.match(r"^\d+\.\d+\.\d+$", ver), f"非法语义化版本号: {ver}"
    assert v_info.get("releases") and v_info["releases"][0]["version"] == ver

    remake_html = (static_dir / "remake.html").read_text(encoding="utf-8")
    assert f'/static/remake.css?v={ver}' in remake_html
    assert (
        f'/static/remake.js?v={ver}' in remake_html
        or f'/static/js/main.js?v={ver}' in remake_html
    )
    assert f"版本 v{ver}" in remake_html

    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    assert f'/static/styles.css?v={ver}' in index_html
    assert f'/static/app.js?v={ver}' in index_html
    assert f">v{ver}<" in index_html

    # 兼容拆分前 remake.js 或拆分后 static/js/state.js 定义 FRONTEND_VERSION
    version_holder = (
        static_dir / "js" / "state.js"
        if (static_dir / "js" / "state.js").exists()
        else static_dir / "remake.js"
    )
    holder_txt = version_holder.read_text(encoding="utf-8")
    assert f'FRONTEND_VERSION = "{ver}";' in holder_txt

    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    assert f'const FRONTEND_VERSION = "{ver}";' in app_js

    changelog = (config.ROOT_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"v{ver}" in changelog


def test_frontend_static_undefined_and_dom_id_guard():
    """调用 scripts/check_frontend_static.mjs 扫描全量前端 JS 未定义函数、ES Module 导入符号与 HTML DOM ID 一致性。"""
    checker = config.ROOT_DIR / "scripts" / "check_frontend_static.mjs"
    assert checker.exists()
    proc = subprocess.run(
        ["node", str(checker)],
        cwd=str(config.ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"前端静态硬门禁未通过:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    res = json.loads(proc.stdout.strip())
    assert res["ok"] is True
    assert res["checked_js_files"] >= 2


def test_python_bytecode_no_undefined_globals():
    """编译扫描 drama_studio/ 下全部 Python 模块的 CPython 字节码 LOAD_GLOBAL，零容忍拦截任何漏 import 导致的运行时 NameError。"""
    import ast
    import builtins
    import dis
    import importlib

    pkg_dir = config.ROOT_DIR / "drama_studio"
    builtin_names = set(dir(builtins)) | {"__annotations__"}
    checked = 0

    for py_file in sorted(pkg_dir.rglob("*.py")):
        if py_file.name == "__init__.py":
            continue
        rel_parts = py_file.relative_to(config.ROOT_DIR).with_suffix("").parts
        mod_name = ".".join(rel_parts)
        mod = importlib.import_module(mod_name)
        mod_globals = set(mod.__dict__.keys()) | builtin_names
        src = py_file.read_text(encoding="utf-8")
        code = compile(ast.parse(src), str(py_file), "exec")

        def _walk(co):
            missing = []
            for ins in dis.get_instructions(co):
                if ins.opname == "LOAD_GLOBAL" and ins.argval not in mod_globals:
                    missing.append(f"{mod_name}:{ins.positions.lineno} in {co.co_name}() -> {ins.argval}")
            for const in co.co_consts:
                if hasattr(const, "co_code"):
                    missing.extend(_walk(const))
            return missing

        missing_refs = _walk(code)
        assert not missing_refs, "发现未导入或未定义的 Python 全局符号:\n" + "\n".join(missing_refs)
        checked += 1

    assert checked >= 20

