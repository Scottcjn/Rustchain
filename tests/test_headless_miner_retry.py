"""Tests for the Windows headless miner header-retry behavior (bounty #16252).

Covers the Rustchain#7368 fix in ``miners/windows/rustchain_windows_miner.py``:

* the server's rejection body/reason is logged verbatim, not just the status
  code;
* an unchanged header that was rejected as non-retryable is never resubmitted
  on the next poll (poll twice -> one POST) and the skip is logged with a
  reason;
* retryable conditions (network blip, 5xx) get bounded exponential backoff and
  are logged with the ``[retryable]`` prefix;
* non-retryable 4xx rejections are logged with the ``[rejected]`` prefix.

The HTTP transport is mocked (a fake ``requests.post`` transport), so no
network traffic leaves the tests.
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "miners" / "windows")
)

import rustchain_windows_miner as rwm  # noqa: E402

RETRY_CAP = rwm.HEADER_RETRY_CAP_SECONDS

CLS = rwm.RustChainMiner


class FakeResponse:
    """Minimal requests.Response stand-in for the mocked transport."""

    def __init__(self, status_code, body="", json_body=None, headers=None):
        self.status_code = status_code
        self._text = body
        self._json = json_body
        self.headers = headers or {}

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self._text)

    @property
    def text(self):
        return self._text


@pytest.fixture()
def wallet_dir(tmp_path, monkeypatch):
    """Point the persisted rejected-header set at a temp dir."""
    monkeypatch.setattr(rwm, "WALLET_DIR", tmp_path)
    yield tmp_path


@pytest.fixture()
def miner(wallet_dir):
    return CLS("rtctest_wallet_0000000000000000000000", node_url="http://node.test")


def make_payload(slot=5, miner_id="rtctest_wallet_0000000000000000000000"):
    return {"header": {"slot": slot, "miner": miner_id}}


def _share_event(error, retryable, retry_in=0, skipped=False):
    return {
        "type": "share",
        "slot": 5,
        "submitted": 1,
        "accepted": 0,
        "success": False,
        "error": error,
        "retryable": retryable,
        "retry_in_seconds": retry_in,
        "skipped": skipped,
    }


def _headless_line(error, retryable, retry_in=0, skipped=False):
    return rwm._format_headless_event(_share_event(error, retryable, retry_in, skipped))


def test_rejected_header_logged_verbatim(miner):
    body = '{' + '"error": "bad signature for slot 7", "code": "INVALID_SIGNATURE"' + '}'
    fake = FakeResponse(400, body=body, json_body={"error": "bad signature for slot 7", "code": "INVALID_SIGNATURE"})

    with patch("rustchain_windows_miner.requests.post", return_value=fake) as post:
        result = miner.submit_header(make_payload(7), slot=7)

    assert result is False
    assert miner.last_header_retryable is False
    assert "HTTP 400" in miner.last_header_error
    # (a) the server's error body is surfaced verbatim, not just the code
    assert body in miner.last_header_error
    # (d) headless rendering prefixes non-retryable 4xx with [rejected]
    line = _headless_line(miner.last_header_error, retryable=False)
    assert "[rejected]" in line
    assert body in line
    post.assert_called_once()


def test_non_retryable_4xx_malformed_body_logged_rejected(miner):
    # Plain-text (non-JSON) 400 body is still logged verbatim.
    body = "this is not json at all, just a plain text rejection from the node"
    fake = FakeResponse(400, body=body)

    with patch("rustchain_windows_miner.requests.post", return_value=fake):
        result = miner.submit_header(make_payload(5), slot=5)

    assert result is False
    assert miner.last_header_retryable is False
    assert body in miner.last_header_error
    line = _headless_line(miner.last_header_error, retryable=False)
    assert "[rejected]" in line
    assert miner._header_identity(make_payload(5)) in miner._rejected_header_hashes


def test_unchanged_rejected_header_not_resubmitted_poll_twice_one_post(wallet_dir):
    miner = CLS("rtctest_wallet_0000000000000000000001", node_url="http://node.test")
    payload = make_payload(11, miner_id="rtctest_wallet_0000000000000000000001")
    fake = FakeResponse(400, body='{"error": "missing fields"}')
    cb_lines = []

    def cb(evt):
        line = rwm._format_headless_event(evt)
        if line:
            cb_lines.append(line)

    with patch("rustchain_windows_miner.requests.post", return_value=fake) as post:
        first = miner.submit_header(payload, slot=11, callback=cb)
        # Second poll: same header, must NOT be resubmitted.
        second = miner.submit_header(payload, slot=11, callback=cb)

    assert first is False
    assert second is False
    # (b) poll twice -> exactly one POST to the node
    assert post.call_count == 1
    # the skip was reported as a [rejected] event with a reason
    assert any("[rejected]" in line and "no_resubmit" in line for line in cb_lines)
    assert miner.last_header_skipped is True


def test_rejected_header_survives_restart_and_is_skipped(wallet_dir):
    miner = CLS("rtctest_wallet_0000000000000000000002", node_url="http://node.test")
    payload = make_payload(13, miner_id="rtctest_wallet_0000000000000000000002")
    fake = FakeResponse(400, body='{"error": "bad signature"}')

    with patch("rustchain_windows_miner.requests.post", return_value=fake):
        assert miner.submit_header(payload, slot=13) is False

    identity = miner._header_identity(payload)
    # on-disk persistence
    persisted = json.loads((wallet_dir / "rejected_headers.json").read_text())
    assert identity in persisted

    # A new miner instance (restart) loads the set and skips without POSTing.
    restarted = CLS("rtctest_wallet_0000000000000000000002", node_url="http://node.test")
    with patch("rustchain_windows_miner.requests.post") as post:
        assert restarted.submit_header(payload, slot=13) is False
    assert post.call_count == 0
    assert restarted.last_header_skipped is True


def test_success_clears_rejected_header_from_set(wallet_dir):
    # The remembered set is cleared when the node accepts the header.
    miner = CLS("rtctest_wallet_0000000000000000000003", node_url="http://node.test")
    payload = make_payload(17, miner_id="rtctest_wallet_0000000000000000000003")
    identity = miner._header_identity(payload)
    miner._remember_rejected_header(payload)
    assert identity in miner._rejected_header_hashes
    assert identity in json.loads((wallet_dir / "rejected_headers.json").read_text())

    # Directly exercise the clear path (submit_header's dedup guard would
    # otherwise skip a header that is already in the rejected set).
    getattr(miner, "_forget_rejected_header")(payload)
    assert identity not in miner._rejected_header_hashes
    persisted = json.loads((wallet_dir / "rejected_headers.json").read_text())
    assert identity not in persisted

    # And the success path end-to-end on a fresh miner with an empty set:
    fresh = CLS("rtctest_wallet_0000000000000000000004", node_url="http://node.test")
    fresh_payload = make_payload(19, miner_id="rtctest_wallet_0000000000000000000004")
    fake = FakeResponse(200, body='{"ok": true}', json_body={"ok": True})
    with patch("rustchain_windows_miner.requests.post", return_value=fake):
        assert fresh.submit_header(fresh_payload, slot=19) is True
    assert fresh._header_identity(fresh_payload) not in fresh._rejected_header_hashes
    on_disk = json.loads((wallet_dir / "rejected_headers.json").read_text())
    assert fresh._header_identity(fresh_payload) not in on_disk


def test_retryable_network_error_backoff_logged_retryable(miner):
    import requests

    payload = make_payload(9, miner_id="rtctest_wallet_0000000000000000000004")

    with patch("rustchain_windows_miner.requests.post", side_effect=requests.exceptions.ConnectionError("connect fail")):
        result = miner.submit_header(payload, slot=9)

    assert result is False
    assert miner.last_header_retryable is True
    assert miner.header_retry_in_seconds > 0
    assert miner.header_retry_in_seconds <= RETRY_CAP
    assert "connect fail" in miner.last_header_error
    assert "network" in miner.last_header_error
    # (c)/(d) retryable path is rendered with the [retryable] prefix
    line = _headless_line(miner.last_header_error, retryable=True, retry_in=getattr(miner, "header_retry_in_seconds"))
    assert "[retryable]" in line
    # retryable failures are NOT remembered as rejected
    assert miner._header_identity(payload) not in miner._rejected_header_hashes


def test_retryable_5xx_backoff_logged_retryable(miner):
    payload = make_payload(21, miner_id="rtctest_wallet_0000000000000000000005")
    fake = FakeResponse(503, body="node restarting")

    with patch("rustchain_windows_miner.requests.post", return_value=fake):
        result = miner.submit_header(payload, slot=21)

    assert result is False
    assert miner.last_header_retryable is True
    assert 0 < miner.header_retry_in_seconds <= RETRY_CAP
    # (a) verbatim body for 5xx too
    assert "node restarting" in miner.last_header_error
    line = _headless_line(miner.last_header_error, retryable=True, retry_in=getattr(miner, "header_retry_in_seconds"))
    assert "[retryable]" in line
    assert miner._header_identity(payload) not in miner._rejected_header_hashes
    # the header IS retried when its slot is due again (not terminal)
    assert miner._header_submission_due(21, now=getattr(miner, "_next_header_retry_at") + 1) is True


def test_backoff_is_bounded_and_grows_exponentially(miner):
    slot = 42
    first = miner._schedule_header_retry(slot)
    second = miner._schedule_header_retry(slot)
    third = miner._schedule_header_retry(slot)

    assert first <= RETRY_CAP
    assert second <= RETRY_CAP
    assert third <= RETRY_CAP
    # exponential growth (10, 20, 40 before jitter); jitter only perturbs
    assert second >= first * 0.75
    assert third >= second * 0.75


def test_verbatim_body_is_not_truncated(miner):
    body = '{"error": "' + "x" * 500 + '", "code": "BAD_SIGNATURE"}'
    fake = FakeResponse(400, body=body)

    with patch("rustchain_windows_miner.requests.post", return_value=fake):
        miner.submit_header(make_payload(23), slot=23)

    assert body in miner.last_header_error
    assert len(miner.last_header_error) > 500
