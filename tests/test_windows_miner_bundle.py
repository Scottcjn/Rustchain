# SPDX-License-Identifier: MIT
"""Tests for the Windows miner bundle (issue #179).

Covers the tkinter-optional CLI, the PyInstaller spec's tkinter/Tcl-Tk
configuration, the default HTTPS node endpoint, the health-check helper,
and the setup batch file's exit-code propagation.
"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
MINER_PATH = REPO_ROOT / "miners" / "windows" / "rustchain_windows_miner.py"
SPEC_PATH = REPO_ROOT / "miners" / "windows" / "rustchain_windows_miner.spec"
BAT_PATH = REPO_ROOT / "miners" / "windows" / "rustchain_miner_setup.bat"


def load_miner_module(block_tkinter=False):
    spec = importlib.util.spec_from_file_location(
        "rustchain_windows_miner_bundle_test", MINER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    if block_tkinter:
        with patch.dict(sys.modules, {"tkinter": None}):
            spec.loader.exec_module(module)
    else:
        spec.loader.exec_module(module)
    return module


def test_cli_help_works_when_tkinter_is_unavailable(capsys):
    module = load_miner_module(block_tkinter=True)
    assert module.TK_AVAILABLE is False

    with pytest.raises(SystemExit) as exc_info:
        module.main(["--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "--headless" in out
    assert "--node" in out
    assert "--wallet" in out


def test_spec_includes_tkinter_hidden_imports_and_tcl_data():
    content = SPEC_PATH.read_text(encoding="utf-8")
    for name in (
        "tkinter",
        "tkinter.ttk",
        "tkinter.messagebox",
        "tkinter.scrolledtext",
    ):
        assert name in content
    # Tcl/Tk data collection must be wired into the Analysis datas.
    assert "_tcl_tk_datas" in content
    assert "datas=_tcl_tk_datas()" in content


def test_default_endpoint_is_https_and_not_legacy_8088():
    module = load_miner_module()
    assert module.RUSTCHAIN_API == "https://50.28.86.131"
    assert ":8088" not in module.RUSTCHAIN_API


def test_check_health_parses_https_200_response():
    module = load_miner_module()

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"ok": True, "db_rw": True, "version": "2.2.1-rip200"}

    miner = module.RustChainMiner.__new__(module.RustChainMiner)
    miner.node_url = "https://50.28.86.131"

    with patch.object(module.requests, "get", return_value=FakeResponse()) as get:
        result = miner.check_health()

    assert result["ok"] is True
    assert result["db_rw"] is True
    get.assert_called_once()
    args, _kwargs = get.call_args
    assert args[0] == "https://50.28.86.131/health"


def test_check_health_reports_failure_on_connection_error():
    module = load_miner_module()

    miner = module.RustChainMiner.__new__(module.RustChainMiner)
    miner.node_url = "https://50.28.86.131"

    with patch.object(module.requests, "get", side_effect=OSError("offline")):
        result = miner.check_health()

    assert result["ok"] is False
    assert "offline" in result["error"]


def test_setup_bat_propagates_exe_failure():
    content = BAT_PATH.read_text(encoding="utf-8")
    assert "rustchain_windows_miner.exe" in content
    assert "failed to start" in content
    idx = content.index("rustchain_windows_miner.exe")
    tail = content[idx:]
    assert "if errorlevel 1" in tail
    assert "exit /b 1" in tail
