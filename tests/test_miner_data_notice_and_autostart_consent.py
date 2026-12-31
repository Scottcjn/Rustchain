# SPDX-License-Identifier: MIT
"""Miners say what they send, and installers start nothing without a clear yes."""
import importlib.util
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MINERS = {
    "miners/linux/rustchain_linux_miner.py": True,
    "miners/macos/rustchain_mac_miner_v2.4.py": True,
    "miners/macos/rustchain_mac_miner_v2.5.py": True,
    "miners/macos/intel/rustchain_mac_miner_v2.4.py": True,
    "miners/windows/rustchain_windows_miner.py": False,
    "miners/windows/installer/src/rustchain_windows_miner.py": False,
    "miners/power8/rustchain_power8_miner.py": False,
}
INSTALLERS = ("install-miner.sh", "scripts/install.sh", "miners/windows/install-miner.sh")


def _notice(source):
    code = re.search(r"^def data_notice\(.*?(?=^\S)", source.replace("\r\n", "\n"), re.S | re.M)[0]
    scope = {}
    exec(code, scope)  # nosec B102
    return scope["data_notice"]("https://node.example")


@pytest.mark.parametrize("path,sends_serial", MINERS.items())
def test_miner_notice_matches_what_it_sends(path, sends_serial):
    source = (ROOT / path).read_text(encoding="utf-8")
    notice = _notice(source)
    assert "https://node.example" in notice
    for word in ("hostname", "MAC", "wallet name", "public", "169.254.169.254"):
        assert word in notice
    assert ("serial number" in notice) == sends_serial
    assert ('"serial": self.hw_info.get("serial")' in source) == sends_serial
    assert source.count("data_notice(") >= 2, "defined but never shown"


@pytest.mark.parametrize("path", INSTALLERS)
def test_installer_notice_and_tls(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert text.count("show_data_notice") == 2
    for word in ("hostname", "MAC", "serial number", "public", "169.254.169.254"):
        assert word in text
    assert "verify=False" not in text
    subprocess.run(["bash", "-n", str(ROOT / path)], check=True)
    # The address shown is the one the installed miner really uses.
    assert 'NODE_URL="https://rustchain.org"' in text
    # Wallet names are public, so an automatic one must not carry the hostname.
    assert not re.search(r"miner-\$\(hostname", text)


def test_warthog_proof_leaves_out_the_command_line():
    # A miner's command line can hold pool passwords.
    assert '"cmdline"' not in (ROOT / "miners/linux/warthog_sidecar.py").read_text(encoding="utf-8")


def _load(path, monkeypatch):
    monkeypatch.syspath_prepend(str((ROOT / path).parent))
    spec = importlib.util.spec_from_file_location("miner_under_test", ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mac_v25_shows_the_notice_before_contacting_the_node(monkeypatch, capsys):
    module = _load("miners/macos/rustchain_mac_miner_v2.5.py", monkeypatch)
    seen = []

    def fake_get(url, **_):
        seen.append(capsys.readouterr().out)
        return types.SimpleNamespace(status_code=200)

    monkeypatch.setattr(module, "requests", types.SimpleNamespace(
        get=fake_get, exceptions=types.SimpleNamespace(SSLError=OSError)))
    monkeypatch.setattr(module, "FINGERPRINT_AVAILABLE", False)
    monkeypatch.setattr(module, "_load_or_create_attest_key", lambda wallet: (None, None, None))
    module.MacMiner(wallet="w1", node_url="https://node.example")
    assert "WHAT THIS MINER SENDS" in seen[0] and "https://node.example" in seen[0]


def test_windows_installer_miner_runs_no_checks_before_it_starts(monkeypatch):
    module = _load("miners/windows/installer/src/rustchain_windows_miner.py", monkeypatch)
    ran = []
    monkeypatch.setattr(module.RustChainMiner, "_run_fingerprint_checks", lambda self: ran.append(1))
    monkeypatch.setattr(module.RustChainMiner, "_get_hw_info", lambda self: {})
    monkeypatch.setattr(module.requests, "post", lambda *a, **k: types.SimpleNamespace(
        status_code=500, text="", headers={}, json=dict))
    miner = module.RustChainMiner("w1")
    assert not ran
    assert "not checked yet" in module.fingerprint_text(miner.fingerprint_data)
    miner.attest()
    assert ran
    assert "PASSED\n  clock: PASS" in module.fingerprint_text(
        {"all_passed": True, "checks": {"clock": {"passed": True}}})


@pytest.mark.parametrize("path", [p for p in MINERS if "windows" in p])
def test_windows_window_names_the_chosen_node(path, monkeypatch):
    module = _load(path, monkeypatch)
    given = []

    class FakeGui:
        def __init__(self, node_url=None):
            given.append(node_url)

        def run(self):
            pass

    monkeypatch.setattr(module, "RustChainGUI", FakeGui)
    monkeypatch.setattr(module, "TK_AVAILABLE", True)
    assert module.main(["--node", "https://node.example"]) == 0
    assert given == ["https://node.example"]


def _sandbox(tmp_path, already_on=False):
    """Fake curl, sudo, systemctl and python3: no network, no real services."""
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    log = tmp_path / "systemctl.log"
    fakes = {
        "curl": f'''out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2;; -*) shift;; *) url="$1"; shift;; esac; done
cp "{ROOT}/miners/${{url##*/miners/}}" "$out"''',
        "systemctl": f'''case "$*" in *is-enabled*|*is-active*) exit {0 if already_on else 1};; esac
echo "$*" >> "{log}"''',
        "sudo": '[ "$1" = "-n" ] && shift; exec "$@"',
        "python3": f'''if [ "$1" = "-m" ]; then mkdir -p "$3/bin"
printf '#!/bin/sh\\nexit 0\\n' > "$3/bin/python"; cp "$3/bin/python" "$3/bin/pip"; chmod +x "$3/bin/"*
else exec {sys.executable} "$@"; fi''',
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "TERM": "dumb"}
    return env, home, log


def _script(tmp_path, path):
    """The installer to run. The system-wide one is pointed at a private folder."""
    if path != "scripts/install.sh":
        return ROOT / path, ["--wallet", "w1"]
    text = (ROOT / path).read_text(encoding="utf-8")
    system = tmp_path / "system"
    system.mkdir()
    for real in ("/opt/rustchain-miner", "/etc/systemd/system/", "/tmp/rustchain-miner.service"):
        assert real in text
        text = text.replace(real, f"{system}/" + real.strip("/").split("/")[-1] + "/" * real.endswith("/"))
    (system / "system").mkdir()
    stubs = f"""
ensure_python() {{ echo {sys.executable}; }}
ensure_pip_deps() {{ echo "$1"; }}
detect_vm() {{ return 1; }}
download_file() {{ echo x > "$3"; }}
"""
    assert text.rstrip().endswith('main "$@"')
    copy = tmp_path / "install.sh"
    copy.write_text(text.rstrip()[:-len('main "$@"')] + stubs + 'main "$@"\n')
    return copy, []


linux_only = pytest.mark.skipif(
    sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64", "ppc64le")
    or not shutil.which("sha256sum"), reason="runs the Linux path of the installer")
every_installer = pytest.mark.parametrize("path", INSTALLERS)


def _run_without_terminal(env, tmp_path, path, *args):
    script, base = _script(tmp_path, path)
    done = subprocess.run(
        ["bash", str(script), *base, *args], env=env, timeout=60,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, start_new_session=True)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


def _started(log):
    return log.exists() and "restart rustchain-miner" in log.read_text()


@linux_only
@every_installer
def test_no_terminal_means_no_autostart(tmp_path, path):
    env, _, log = _sandbox(tmp_path)
    out = _run_without_terminal(env, tmp_path, path)
    assert "WHAT THE MINER SENDS" in out and "Auto-start is not set up" in out
    assert not log.exists()
    assert not list(tmp_path.rglob("rustchain-miner.service"))


@linux_only
@every_installer
def test_reinstall_says_an_earlier_autostart_is_still_on(tmp_path, path):
    env, _, log = _sandbox(tmp_path, already_on=True)
    out = _run_without_terminal(env, tmp_path, path)
    assert "still ON" in out and "disable --now rustchain-miner" in out
    assert not log.exists()


@linux_only
@every_installer
def test_reinstall_keeps_the_wallet_name(tmp_path, path):
    env, home, _ = _sandbox(tmp_path)
    script, _ = _script(tmp_path, path)
    run = lambda: subprocess.run(  # noqa: E731
        ["bash", str(script)], env=env, timeout=60, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, start_new_session=True, check=True)
    names = []
    for _ in range(2):
        run()
        saved = [p for p in tmp_path.rglob("*") if p.name in ("start.sh", "config.json")]
        names.append(re.search(r"miner-[0-9a-f]{8}\b", saved[0].read_text())[0])
    assert names[0] == names[1]


@linux_only
@every_installer
def test_service_flag_sets_up_autostart(tmp_path, path):
    env, _, log = _sandbox(tmp_path)
    _run_without_terminal(env, tmp_path, path, "--service")
    assert len(list(tmp_path.rglob("rustchain-miner.service"))) == 1
    assert "enable rustchain-miner" in log.read_text() and _started(log)


@linux_only
@pytest.mark.parametrize("path", ["install-miner.sh", "miners/windows/install-miner.sh"])
def test_dry_run_changes_nothing(tmp_path, path):
    env, home, log = _sandbox(tmp_path)
    _run_without_terminal(env, tmp_path, path, "--dry-run", "--service")
    assert list(home.iterdir()) == [] and not log.exists()


@linux_only
@every_installer
@pytest.mark.parametrize("answer,starts", [("y\n", True), ("n\n", False), ("\n", False)])
def test_terminal_answer_decides(tmp_path, path, answer, starts):
    env, _, log = _sandbox(tmp_path)
    script, args = _script(tmp_path, path)
    pid, tty = pty.fork()
    if pid == 0:
        os.execve("/bin/bash", ["bash", str(script), *args], env)
    seen, named, answered, deadline = b"", False, False, time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if not select.select([tty], [], [], 1)[0]:
                continue
            try:
                chunk = os.read(tty, 4096)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
            if not named and b"Enter your wallet ID" in seen:
                os.write(tty, b"w1\n")
                named = True
            if not answered and b"[y/N]" in seen:
                assert not log.exists(), "started before the answer"
                os.write(tty, answer.encode())
                answered = True
    finally:
        os.close(tty)
        status = os.waitpid(pid, 0)[1]
    assert answered and status == 0, seen.decode(errors="replace")
    assert _started(log) is starts
