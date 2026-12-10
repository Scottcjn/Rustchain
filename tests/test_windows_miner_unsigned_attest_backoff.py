# SPDX-License-Identifier: MIT
"""Windows miner: never half-sign an attestation, and back off on 4xx.

When PyNaCl or miner_crypto.py was missing, the Windows source miner attached
a ``sha512_legacy`` ``signature`` with no ``public_key``. The node answers
that shape with ``400 INCOMPLETE_SIGNATURE``, and the miner retried every
~10 s with no backoff, so one broken install produced thousands of rejected
requests a day.

These tests prove:

* signing unavailable -> the payload carries NONE of ``signature`` /
  ``public_key`` / ``signature_type``, and the operator is warned once;
* signing available -> all three are present and the signature verifies;
* a 4xx attest rejection backs off exponentially (capped, reset on success,
  ``Retry-After`` honoured on 429) and the mining loop does not contact the
  node while the backoff is running; 5xx keeps the normal cadence.
"""

import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WINDOWS_DIR = ROOT / "miners" / "windows"
MINER_PATH = WINDOWS_DIR / "rustchain_windows_miner.py"
SETUP_BAT = WINDOWS_DIR / "rustchain_miner_setup.bat"
WALLET = "RTC02811ff5e2bb4bb4b95eee44c5429cd9525496e7"
SIGNATURE_FIELDS = ("signature", "public_key", "signature_type")

_counter = [0]


def _load_windows_miner():
    _counter[0] += 1
    spec = importlib.util.spec_from_file_location(
        f"windows_miner_half_signed_{_counter[0]}", MINER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Resp:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._payload


INCOMPLETE_400 = dict(
    status_code=400,
    payload={
        "ok": False,
        "error": "incomplete_signature",
        "code": "INCOMPLETE_SIGNATURE",
        "message": "Both signature and public_key are required together.",
    },
)


class _FakeNode:
    """Scripted /attest/challenge + /attest/submit endpoint."""

    def __init__(self, submit_responses):
        self.submit_responses = list(submit_responses)
        self.submitted = []
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(url)
        if url.endswith("/attest/challenge"):
            return _Resp(200, {"nonce": "test-nonce-abc123"})
        if url.endswith("/attest/submit"):
            self.submitted.append(kwargs["json"])
            spec = self.submit_responses.pop(0)
            return spec if isinstance(spec, _Resp) else _Resp(**spec)
        raise AssertionError(f"unexpected URL {url}")


class _Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def monotonic(self):
        return self.now


def _make_miner(monkeypatch, module, node, *, crypto=False):
    """Build a miner wired to *node*, without touching the real keystore."""
    monkeypatch.setattr(module.requests, "post", node.post)
    monkeypatch.setattr(module, "FINGERPRINT_AVAILABLE", False)
    monkeypatch.setattr(module, "CRYPTO_AVAILABLE", crypto)
    monkeypatch.setattr(module.random, "uniform", lambda *_a: 1.0)  # no jitter
    miner = module.RustChainMiner(WALLET)
    miner._collect_entropy = lambda: {"variance_ns": 42.5}
    miner._build_pow_proof = lambda: None
    return miner


# ---------------------------------------------------------------------------
# Payload shape
# ---------------------------------------------------------------------------

def test_unsigned_payload_has_no_signature_fields_when_crypto_unavailable(
    monkeypatch, capsys
):
    module = _load_windows_miner()
    node = _FakeNode([{"payload": {"ok": True}}])
    miner = _make_miner(monkeypatch, module, node, crypto=False)

    assert miner.attest() is True

    (payload,) = node.submitted
    for field in SIGNATURE_FIELDS:
        assert field not in payload
    # Nothing that looks like the old pseudo-signature survives anywhere.
    assert "sha512_legacy" not in json.dumps(payload)
    # The rest of the attestation is intact.
    assert payload["miner"] == WALLET
    assert payload["report"]["nonce"] == "test-nonce-abc123"

    err = capsys.readouterr().err
    assert "[SIGNING][WARN]" in err
    assert "UNSIGNED" in err
    assert "PyNaCl" in err
    assert "miner_crypto.py" in err
    assert "PyNaCl" in miner.last_signing_warning


def test_unsigned_warning_is_logged_once_not_every_cycle(monkeypatch, capsys):
    module = _load_windows_miner()
    node = _FakeNode([{"payload": {"ok": True}}] * 3)
    miner = _make_miner(monkeypatch, module, node, crypto=False)

    for _ in range(3):
        assert miner.attest() is True

    assert capsys.readouterr().err.count("[SIGNING][WARN]") == 1
    assert len(node.submitted) == 3


def test_missing_public_key_never_yields_a_lone_signature(monkeypatch, capsys):
    """A keypair without a usable public key must not produce a half pair."""
    module = _load_windows_miner()
    node = _FakeNode([{"payload": {"ok": True}}])
    monkeypatch.setattr(
        module, "get_or_create_keypair", lambda: {"private_key": "priv"}
    )
    monkeypatch.setattr(module, "sign_payload", lambda *_a: "sig")
    monkeypatch.setattr(module, "canonical_json", lambda p: b"{}")
    miner = _make_miner(monkeypatch, module, node, crypto=True)

    assert miner.attest() is True

    (payload,) = node.submitted
    for field in SIGNATURE_FIELDS:
        assert field not in payload
    assert "[SIGNING][WARN]" in capsys.readouterr().err


def test_signing_failure_falls_through_fully_unsigned(monkeypatch):
    module = _load_windows_miner()
    node = _FakeNode([{"payload": {"ok": True}}])

    def boom(*_a):
        raise RuntimeError("signing backend exploded")

    monkeypatch.setattr(
        module,
        "get_or_create_keypair",
        lambda: {"private_key": "priv", "public_key": "pub"},
    )
    monkeypatch.setattr(module, "sign_payload", boom)
    monkeypatch.setattr(
        module, "canonical_json", lambda p: json.dumps(p, sort_keys=True).encode()
    )
    miner = _make_miner(monkeypatch, module, node, crypto=True)

    assert miner.attest() is True
    (payload,) = node.submitted
    for field in SIGNATURE_FIELDS:
        assert field not in payload


def test_signed_payload_has_all_three_fields_and_verifies(monkeypatch, capsys):
    pytest.importorskip("nacl.signing")
    # Load the module shipped next to the Windows miner by path, so a
    # same-named module from another miner directory cannot shadow it.
    crypto_spec = importlib.util.spec_from_file_location(
        "windows_miner_crypto_under_test", WINDOWS_DIR / "miner_crypto.py"
    )
    miner_crypto = importlib.util.module_from_spec(crypto_spec)
    crypto_spec.loader.exec_module(miner_crypto)

    keypair = miner_crypto.generate_keypair()  # in memory only
    module = _load_windows_miner()
    node = _FakeNode([{"payload": {"ok": True}}])
    monkeypatch.setattr(module, "get_or_create_keypair", lambda: keypair)
    monkeypatch.setattr(module, "sign_payload", miner_crypto.sign_payload)
    monkeypatch.setattr(module, "canonical_json", miner_crypto.canonical_json)
    miner = _make_miner(monkeypatch, module, node, crypto=True)

    assert miner.attest() is True

    (payload,) = node.submitted
    for field in SIGNATURE_FIELDS:
        assert payload.get(field), field
    assert payload["signature_type"] == "canonical_json"
    assert payload["public_key"] == keypair["public_key"]
    signed_part = {k: v for k, v in payload.items() if k not in SIGNATURE_FIELDS}
    # Same canonical bytes the node rebuilds before verifying.
    canonical = json.dumps(signed_part, sort_keys=True, separators=(",", ":")).encode()
    assert miner_crypto.verify_signature(
        canonical, payload["signature"], payload["public_key"]
    )
    assert "[SIGNING][WARN]" not in capsys.readouterr().err
    assert miner.last_signing_warning == ""


# ---------------------------------------------------------------------------
# Backoff on 4xx rejections
# ---------------------------------------------------------------------------

def test_400_rejection_backs_off_exponentially_and_caps(monkeypatch):
    module = _load_windows_miner()
    clock = _Clock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    node = _FakeNode([INCOMPLETE_400] * 12)
    miner = _make_miner(monkeypatch, module, node)

    delays = []
    for _ in range(12):
        assert miner.attest() is False
        delays.append(miner.attest_retry_in_seconds)
        assert miner._attest_backoff_remaining() == pytest.approx(delays[-1])
        clock.now += delays[-1]  # wait the backoff out

    assert delays[:7] == [10, 20, 40, 80, 160, 320, 600]
    assert all(d == module.ATTEST_RETRY_CAP_SECONDS == 600 for d in delays[6:])
    assert "INCOMPLETE_SIGNATURE" in miner.last_attestation_error


def test_jitter_never_exceeds_the_cap(monkeypatch):
    module = _load_windows_miner()
    node = _FakeNode([INCOMPLETE_400] * 12)
    miner = _make_miner(monkeypatch, module, node)
    monkeypatch.setattr(module.random, "uniform", lambda _lo, hi: hi)

    for _ in range(12):
        miner.attest()
        assert miner.attest_retry_in_seconds <= module.ATTEST_RETRY_CAP_SECONDS


def test_mine_loop_does_not_contact_node_during_backoff(monkeypatch):
    """The regression itself: a rejected client must stop hammering the node."""
    module = _load_windows_miner()
    clock = _Clock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    node = _FakeNode([INCOMPLETE_400] * 400)
    miner = _make_miner(monkeypatch, module, node)
    events = []

    # First tick: one challenge + one submit, rejected.
    assert miner._ensure_ready(events.append) is False
    assert len(node.submitted) == 1
    calls_after_first = len(node.calls)
    assert len(events) == 1
    assert "INCOMPLETE_SIGNATURE" in events[0]["message"]
    assert "next attempt in 10s" in events[0]["message"]

    # The old loop retried every 10 s. Simulate nine 1 s-apart ticks inside the
    # 10 s window: no network traffic and no repeated error spam.
    for _ in range(9):
        clock.now += 1
        assert miner._ensure_ready(events.append) is False
    assert len(node.calls) == calls_after_first
    assert len(events) == 1

    # Once the window has passed, exactly one more attempt goes out, and the
    # next window is longer.
    clock.now += 1.5
    assert miner._ensure_ready(events.append) is False
    assert len(node.submitted) == 2
    assert miner.attest_retry_in_seconds == 20

    # Over a simulated hour of 10 s ticks the node sees a handful of requests
    # (the ramp, then one per 10 min cap), not the ~360 the old loop sent.
    for _ in range(360):
        clock.now += 10
        miner._ensure_ready(events.append)
    assert len(node.submitted) <= 15
    assert len(events) == len(node.submitted)


def test_backoff_resets_after_accepted_attestation(monkeypatch):
    module = _load_windows_miner()
    clock = _Clock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    node = _FakeNode(
        [INCOMPLETE_400, INCOMPLETE_400, {"payload": {"ok": True}}, INCOMPLETE_400]
    )
    miner = _make_miner(monkeypatch, module, node)

    assert miner.attest() is False
    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 20

    assert miner.attest() is True
    assert miner._attest_reject_attempts == 0
    assert miner._attest_backoff_remaining() == 0
    assert miner.attest_retry_in_seconds == 0
    assert miner.last_attestation_error == ""

    # A later rejection starts again from the base delay.
    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 10


def test_429_honours_retry_after_seconds(monkeypatch):
    module = _load_windows_miner()
    clock = _Clock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    node = _FakeNode(
        [
            {"status_code": 429, "payload": {"ok": False, "code": "IP_RATE_LIMIT"},
             "headers": {"Retry-After": "120"}},
            # Shorter than our own backoff: the larger value wins.
            {"status_code": 429, "payload": {"ok": False}, "headers": {"Retry-After": "1"}},
            # Absurd value is bounded.
            {"status_code": 429, "payload": {"ok": False},
             "headers": {"Retry-After": "999999"}},
            # Garbage is ignored.
            {"status_code": 429, "payload": {"ok": False},
             "headers": {"Retry-After": "soon"}},
            # No header at all: plain exponential backoff.
            {"status_code": 429, "payload": {"ok": False}},
        ]
    )
    miner = _make_miner(monkeypatch, module, node)

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 120
    assert miner._attest_backoff_remaining() == 120

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 20

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == module.ATTEST_RETRY_AFTER_MAX_SECONDS

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 80

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 160


def test_retry_after_is_only_honoured_on_429(monkeypatch):
    module = _load_windows_miner()
    node = _FakeNode([dict(INCOMPLETE_400, headers={"Retry-After": "300"})])
    miner = _make_miner(monkeypatch, module, node)

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 10


def test_5xx_and_network_errors_keep_normal_cadence(monkeypatch):
    module = _load_windows_miner()
    node = _FakeNode([{"status_code": 503, "payload": {"ok": False}}])
    miner = _make_miner(monkeypatch, module, node)

    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 0
    assert miner._attest_backoff_remaining() == 0

    def refuse(*_a, **_k):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(module.requests, "post", refuse)
    assert miner.attest() is False
    assert miner.attest_retry_in_seconds == 0
    assert miner._attest_backoff_remaining() == 0


def test_challenge_4xx_also_backs_off(monkeypatch):
    module = _load_windows_miner()
    miner = _make_miner(monkeypatch, module, _FakeNode([]))
    monkeypatch.setattr(
        module.requests,
        "post",
        lambda *_a, **_k: _Resp(429, {"ok": False}, {"Retry-After": "45"}),
    )

    assert miner.attest() is False
    assert "challenge rejected" in miner.last_attestation_error
    assert miner.attest_retry_in_seconds == 45


# ---------------------------------------------------------------------------
# Source / bootstrap guards
# ---------------------------------------------------------------------------

def test_miner_source_has_no_legacy_pseudo_signature():
    source = MINER_PATH.read_text(encoding="utf-8")
    assert "sha512_legacy" not in source
    assert "hashlib.sha512" not in source
    assert "Server accepts but" not in source


def test_setup_bat_fails_when_crypto_module_is_missing():
    text = SETUP_BAT.read_text(encoding="utf-8", errors="replace")

    # No path may skip the crypto module and still reach "Miner is ready".
    assert ":crypto_ready" not in text
    assert "goto :crypto_ready" not in text
    assert "legacy unsigned mode" not in text

    lines = [line.strip() for line in text.splitlines()]
    start = lines.index('if not exist "%CRYPTO_SCRIPT%" (')
    block = lines[start:lines.index(")", start)]
    assert any("ERROR: miner_crypto.py could not be downloaded" in l for l in block)
    assert "exit /b 1" in block
    assert start < lines.index("echo Miner is ready. Run:")

    # :verify_crypto must fail, not pass, when the file is absent.
    verify = lines[lines.index(":verify_crypto"):]
    guard = verify[: verify.index(")") + 1]
    assert guard[1] == 'if not exist "%CRYPTO_SCRIPT%" ('
    assert "exit /b 1" in guard
    assert "exit /b 0" not in guard


def test_setup_bat_fails_when_dependency_install_fails():
    lines = [
        line.strip()
        for line in SETUP_BAT.read_text(encoding="utf-8", errors="replace").splitlines()
    ]
    install = lines.index('python -m pip install -r "%REQUIREMENTS%"')
    assert lines[install + 1] == "if errorlevel 1 ("
    block = lines[install + 1:lines.index(")", install)]
    assert "exit /b 1" in block
    assert "PyNaCl" in (WINDOWS_DIR / "requirements-miner.txt").read_text()
