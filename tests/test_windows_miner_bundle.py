# SPDX-License-Identifier: MIT
"""Tests for the Windows miner bundle (issue #179).

Covers the tkinter-optional CLI, the PyInstaller spec's Tcl/Tk data
collection (where CPython actually keeps it: base_prefix/tcl and DLLs),
and the setup batch file's exit-code propagation.
"""

import importlib.util
import os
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


def load_spec_datas():
    """Exec only the spec's _tcl_tk_datas() helper, with Analysis left out."""
    src = SPEC_PATH.read_text(encoding="utf-8")
    start = src.index("def _tcl_tk_datas")
    end = src.index("a = Analysis")
    namespace = {"os": os, "__name__": "spec_helper"}
    # Executes only the repo-controlled spec helper text, never external input.
    exec(compile(src[start:end], "rustchain_windows_miner.spec", "exec"), namespace)  # nosec B102
    return namespace["_tcl_tk_datas"]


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


def test_tcl_tk_datas_collects_from_base_prefix_and_dlls(tmp_path, monkeypatch):
    """CPython keeps the Tcl/Tk script libraries in <base_prefix>/tcl and the
    runtime DLLs in <base_prefix>/DLLs on Windows, not inside the tkinter
    package. A helper that only looks next to tkinter collects nothing."""
    for sub in ("tcl/tcl8.6", "tcl/tk8.6", "DLLs"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "DLLs" / "tcl86t.dll").write_bytes(b"dll")
    (tmp_path / "DLLs" / "tk86t.dll").write_bytes(b"dll")
    (tmp_path / "tcl" / "tcl8.6" / "init.tcl").write_text("")

    monkeypatch.setattr(sys, "base_prefix", str(tmp_path))
    datas = load_spec_datas()()

    dests = sorted(str(Path(dest)) for _src, dest in datas)
    assert dests == [
        ".",
        ".",
        str(Path("tcl") / "tcl8.6"),
        str(Path("tcl") / "tk8.6"),
    ]
    srcs = sorted(Path(src).name for src, _dest in datas)
    assert srcs == ["tcl8.6", "tcl86t.dll", "tk8.6", "tk86t.dll"]


def test_setup_bat_propagates_exe_failure():
    content = BAT_PATH.read_text(encoding="utf-8")
    assert "rustchain_windows_miner.exe" in content
    assert "failed to start" in content
    idx = content.index("rustchain_windows_miner.exe")
    tail = content[idx:]
    assert "if errorlevel 1" in tail
    assert "exit /b 1" in tail
