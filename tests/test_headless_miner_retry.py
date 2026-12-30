"""Windows headless miner: header failure diagnostics (follow-up to #7368).

The slot-handled and backoff behaviour was fixed on main by #8648 and is
tested in test_windows_headless_rejected_slot_retry.py and
test_windows_installer_headless_rejected_header_retry.py. This file covers
what this change adds on top, for BOTH copies of the miner:

* the failure text taken from the node's reply is capped at 240 characters
  and has control characters removed;
* connection failures and timeouts are tagged ``(network)`` / ``(timeout)``;
* headless share lines for a failed submission start with ``[retryable]`` or
  ``[rejected]``;
* no list of rejected headers is kept, in memory or on disk, so a restarted
  miner submits again.

``requests.post`` is replaced in every test; nothing reaches the network.
"""

import importlib.util
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
COPIES = {
    "standalone": ROOT / "miners" / "windows" / "rustchain_windows_miner.py",
    "installer": (
        ROOT / "miners" / "windows" / "installer" / "src"
        / "rustchain_windows_miner.py"
    ),
}
WALLET = "RTC02811ff5e2bb4bb4b95eee44c5429cd9525496e7"
SLOT = 27455


class FakeResponse:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self.ok = 200 <= status_code < 400
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


@pytest.fixture(params=sorted(COPIES))
def copy(request, tmp_path, monkeypatch):
    """One loaded miner module per copy, with HOME pointed at a temp dir."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    spec = importlib.util.spec_from_file_location(
        f"windows_miner_diag_{request.param}", COPIES[request.param])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        module.RustChainMiner, "_get_hw_info",
        lambda self: {"family": "windows", "arch": "x86_64"},
        raising=False)
    monkeypatch.setattr(
        module.RustChainMiner, "_run_fingerprint_checks",
        lambda self: None, raising=False)
    module._copy_name = request.param
    module._home = tmp_path
    return module


def make_miner(module):
    miner = module.RustChainMiner(WALLET)
    miner.node_url = "https://node.invalid"
    return miner


def submit(module, miner, slot=SLOT):
    """Call submit_header the way each copy's mining loop does."""
    payload = {"header": {"slot": slot, "miner": WALLET}}
    if module._copy_name == "installer":
        return miner.submit_header(payload, slot)
    return miner.submit_header(payload)


def post_returning(monkeypatch, module, response, calls=None):
    def fake_post(*_args, **_kwargs):
        if calls is not None:
            calls.append(1)
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(module.requests, "post", fake_post)


def share_line(module, miner, retry_in=0):
    return module._format_headless_event({
        "type": "share",
        "slot": SLOT,
        "submitted": 1,
        "accepted": 0,
        "success": False,
        "error": miner.last_header_error,
        "retryable": miner.last_header_retryable,
        "retry_in_seconds": retry_in,
    })


def test_terminal_rejection_shows_reason_with_rejected_prefix(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy, FakeResponse(
        403, {"ok": False, "code": "NO_PUBKEY",
              "error": "no pubkey registered for miner"}))

    assert submit(copy, miner) is False
    assert miner.last_header_retryable is False
    assert miner.last_header_error == (
        "HTTP 403 code=NO_PUBKEY error=no pubkey registered for miner")
    line = share_line(copy, miner)
    assert line.startswith("[rejected] [share] slot=27455 ")
    assert line.endswith("class=terminal no_retry")
    assert "error=HTTP 403 code=NO_PUBKEY" in line


def test_plain_text_body_is_capped_at_240_characters(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy, FakeResponse(400, text="x" * 5000))

    submit(copy, miner)

    assert miner.last_header_error == "HTTP 400 body=" + "x" * 240


def test_json_reason_is_capped_at_240_characters(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy, FakeResponse(400, {"error": "y" * 5000}))

    submit(copy, miner)

    assert miner.last_header_error == "HTTP 400 error=" + "y" * 240


def test_control_characters_are_removed_from_body(copy, monkeypatch):
    miner = make_miner(copy)
    page = "<html>\r\n<h1>502 Bad Gateway</h1>\n\x1b[31mred\x1b[0m\x00\t</html>"
    post_returning(monkeypatch, copy, FakeResponse(502, text=page))

    submit(copy, miner)

    assert miner.last_header_error == (
        "HTTP 502 body=<html> <h1>502 Bad Gateway</h1> [31mred [0m </html>")
    line = share_line(copy, miner, retry_in=10)
    assert "\n" not in line and "\r" not in line and "\x1b" not in line


def test_control_characters_are_removed_from_json_reason(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy, FakeResponse(
        400, {"error": "bad\nsignature\x1b[2J", "message": "line1\r\nline2"}))

    submit(copy, miner)

    assert miner.last_header_error == (
        "HTTP 400 error=bad signature [2J message=line1 line2")


def test_connection_error_is_tagged_network_and_retryable(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy,
                   requests.exceptions.ConnectionError("connect\nfail"))

    assert submit(copy, miner) is False
    assert miner.last_header_retryable is True
    assert miner.last_header_error == (
        "header request failed (network): connect fail")
    assert 0 < miner.header_retry_in_seconds <= copy.HEADER_RETRY_CAP_SECONDS
    line = share_line(copy, miner, retry_in=miner.header_retry_in_seconds)
    assert line.startswith("[retryable] [share] slot=27455 ")
    assert "class=retryable retry_in=" in line


@pytest.mark.parametrize("exc_type", [
    requests.exceptions.Timeout,
    requests.exceptions.ReadTimeout,
    requests.exceptions.ConnectTimeout,
])
def test_timeouts_are_tagged_timeout_and_retryable(copy, monkeypatch, exc_type):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy, exc_type("took too long"))

    assert submit(copy, miner) is False
    assert miner.last_header_retryable is True
    assert miner.last_header_error == (
        "header request failed (timeout): took too long")


def test_other_exceptions_keep_the_untagged_message(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy, RuntimeError("boom"))

    assert submit(copy, miner) is False
    assert miner.last_header_retryable is True
    assert miner.last_header_error == "header request failed: boom"


def test_retryable_status_gets_retryable_prefix(copy, monkeypatch):
    miner = make_miner(copy)
    post_returning(monkeypatch, copy,
                   FakeResponse(503, text="node restarting"))

    assert submit(copy, miner) is False
    assert miner.last_header_retryable is True
    assert miner.last_header_error == "HTTP 503 body=node restarting"
    assert share_line(copy, miner, retry_in=10).startswith("[retryable] ")


def test_successful_share_line_has_no_prefix(copy):
    line = copy._format_headless_event({
        "type": "share", "slot": SLOT, "submitted": 1, "accepted": 1,
        "success": True,
    })
    assert line.startswith("[share] slot=27455 ")
    assert line.endswith(" OK")


def test_no_rejected_header_list_is_kept(copy, monkeypatch):
    for name in ("_rejected_headers_path", "REJECTED_HEADERS_MAX_ENTRIES"):
        assert not hasattr(copy, name)
    miner = make_miner(copy)
    for name in ("_rejected_header_hashes", "_remember_rejected_header",
                 "_load_rejected_headers", "last_header_skipped"):
        assert not hasattr(miner, name)

    before = sorted(p.name for p in copy._home.rglob("*"))
    post_returning(monkeypatch, copy, FakeResponse(403, {"error": "no pubkey"}))
    submit(copy, miner)
    after = sorted(p.name for p in copy._home.rglob("*"))
    assert after == before
    assert "rejected_headers.json" not in after


def test_restarted_miner_submits_the_same_slot_again(copy, monkeypatch):
    """After a terminal rejection, a new process must not be blocked.

    The usual fix for "no pubkey registered" is to repair the registration
    and restart the miner; the restarted miner has to reach the node.
    """
    calls = []
    post_returning(monkeypatch, copy,
                   FakeResponse(403, {"error": "no pubkey"}), calls)
    first = make_miner(copy)
    assert submit(copy, first) is False
    assert first._header_submission_due(SLOT, now=1e12) is False
    assert len(calls) == 1

    post_returning(monkeypatch, copy, FakeResponse(200, {"ok": True}), calls)
    restarted = make_miner(copy)
    assert restarted._header_submission_due(SLOT) is True
    assert submit(copy, restarted) is True
    assert len(calls) == 2
    assert restarted.last_header_error == ""
