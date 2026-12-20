# SPDX-License-Identifier: MIT
"""scripts/install.sh must put only a path into the miner's start command.

ensure_python and ensure_pip_deps return the interpreter on stdout. Progress
messages and package manager output used to land there too, so the systemd unit
got an ExecStart that could not start.
"""
import os
import re
import subprocess
from pathlib import Path

SCRIPT = (Path(__file__).parent.parent / "scripts" / "install.sh").read_text(encoding="utf-8")


def _function(name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}$", SCRIPT, re.M | re.S).group(0)


def _run(tmp_path, call, python_body):
    tools = tmp_path / "bin"
    tools.mkdir()
    # Every Python name the installer tries, plus pip, is a noisy stand-in.
    for name in ("python3", "python3.12", "python3.11", "python3.10", "python3.9", "pip"):
        tool = tools / name
        tool.write_text("#!/bin/bash\n" + python_body)
        tool.chmod(0o755)
    helpers = "\n".join(re.findall(r"^(?:RED|GREEN|YELLOW|CYAN|BOLD|NC)=.*$|^(?:info|ok|warn|err|banner)\(\).*$", SCRIPT, re.M))
    script = "\n".join([helpers, _function("ensure_python"), _function("ensure_pip_deps"),
                        f'INSTALL_DIR="{tmp_path}"', call])
    env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}")
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30), tools


def test_ensure_python_returns_only_the_path(tmp_path):
    result, tools = _run(tmp_path, "ensure_python", "echo 3.12\n")
    assert result.stdout == f"{tools}/python3\n"
    assert "Python found" in result.stderr


def test_ensure_pip_deps_returns_only_the_path(tmp_path):
    result, tools = _run(tmp_path, 'ensure_pip_deps "$(command -v python3)"', '[ "$1" = "-c" ] || echo noise from pip\n')
    assert result.stdout == f"{tools}/python3\n"


def test_ensure_pip_deps_with_venv_returns_only_the_path(tmp_path):
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "venv" / "bin" / "activate").write_text("")
    body = '[ "$1" = "-c" ] && exit 1\necho noise\n'
    result, _ = _run(tmp_path, 'ensure_pip_deps "$(command -v python3)"', body)
    assert result.stdout == f"{tmp_path}/venv/bin/python3\n"


def test_package_manager_output_stays_out_of_the_path():
    assert re.search(r"^    esac >&2$", _function("ensure_python"), re.M)
