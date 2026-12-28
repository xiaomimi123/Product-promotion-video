"""全局测试公共夹具：隔离线上接单开关与可变运行态文件。"""

from __future__ import annotations

import pytest

from drama_studio.web import app as web_app_module


@pytest.fixture(autouse=True)
def _isolate_intake_state_file(monkeypatch, tmp_path):
    """隔离接单开关文件，避免线上暂停接单影响常规自动化回归测试，也避免测试污染线上状态。"""
    monkeypatch.setattr(web_app_module, "INTAKE_STATE_FILE", tmp_path / "intake_state.json")
