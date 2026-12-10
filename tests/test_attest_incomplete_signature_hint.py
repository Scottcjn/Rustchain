# SPDX-License-Identifier: MIT
"""/attest/submit: a half-signed attestation is rejected with a useful hint.

The Windows source miner used to attach a ``sha512_legacy`` pseudo-signature
with no ``public_key`` whenever PyNaCl / miner_crypto.py was missing. The node
rejects a lone ``signature`` (or lone ``public_key``) with
``400 INCOMPLETE_SIGNATURE`` - by design, so a stripped key can never silently
downgrade a signed request to the unsigned path. A fielded client looped on
that reply thousands of times a day because the message did not say what to do.

These tests pin the contract:

* lone ``signature`` / lone ``public_key`` -> 400 ``INCOMPLETE_SIGNATURE`` with
  an update hint, and one log line carrying the miner id and the trusted
  client IP (never raw ``X-Forwarded-For``);
* the old ``sha512_legacy`` shape is NOT tolerated (still 400);
* a valid signed pair -> 200, a bad pair -> 400 ``INVALID_SIGNATURE``,
  no signature fields at all -> 200;
* the payloads the Windows miner actually builds (signing unavailable, and
  signing available) are both accepted by the node handler in-process.
"""

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import nacl.signing  # noqa: F401
    HAVE_NACL = True
except Exception:
    HAVE_NACL = False

ROOT = Path(__file__).resolve().parents[1]
NODE_DIR = str(ROOT / "node")
MODULE_PATH = str(ROOT / "node" / "rustchain_v2_integrated_v2.2.1_rip200.py")
WINDOWS_MINER_PATH = ROOT / "miners" / "windows" / "rustchain_windows_miner.py"
WINDOWS_MINER_DIR = str(ROOT / "miners" / "windows")

EXTRA_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS blocked_wallets (wallet TEXT PRIMARY KEY, reason TEXT)",
    "CREATE TABLE IF NOT EXISTS ip_rate_limit (client_ip TEXT NOT NULL, miner_id TEXT NOT NULL, ts INTEGER NOT NULL, PRIMARY KEY (client_ip, miner_id))",
    "CREATE TABLE IF NOT EXISTS miner_attest_recent (miner TEXT PRIMARY KEY, ts_ok INTEGER NOT NULL, device_family TEXT, device_arch TEXT, entropy_score REAL DEFAULT 0, fingerprint_passed INTEGER DEFAULT 0, source_ip TEXT, warthog_bonus REAL DEFAULT 1.0)",
    "CREATE TABLE IF NOT EXISTS hardware_bindings (hardware_id TEXT PRIMARY KEY, bound_miner TEXT NOT NULL, device_arch TEXT, device_model TEXT, bound_at INTEGER NOT NULL, attestation_count INTEGER DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS miner_header_keys (miner_id TEXT PRIMARY KEY, pubkey_hex TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS miner_macs (miner TEXT NOT NULL, mac_hash TEXT NOT NULL, first_ts INTEGER NOT NULL, last_ts INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (miner, mac_hash))",
]

FINGERPRINT = {
    "checks": {
        "anti_emulation": {"passed": True, "data": {"vm_indicators": []}},
        "clock_drift": {"passed": True, "data": {"cv": 0.05, "samples": 64}},
    },
    "all_passed": True,
}

_ENV_KEYS = (
    "RC_ADMIN_KEY",
    "RUSTCHAIN_DB_PATH",
    "RTC_ATTEST_ENFORCE_MODE",
    "RTC_UNSIGNED_ATTEST_ALLOWLIST",
    "RC_TRUSTED_PROXY_IPS",
)


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


class TestAttestIncompleteSignature(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._prev_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["RC_ADMIN_KEY"] = "0123456789abcdef0123456789abcdef"
        # The default (production) phase: unsigned attestations are accepted.
        os.environ.pop("RTC_ATTEST_ENFORCE_MODE", None)
        os.environ.pop("RTC_UNSIGNED_ATTEST_ALLOWLIST", None)
        os.environ.pop("RC_TRUSTED_PROXY_IPS", None)
        if NODE_DIR not in sys.path:
            sys.path.insert(0, NODE_DIR)

    @classmethod
    def tearDownClass(cls):
        for key, value in cls._prev_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls._tmp.cleanup()

    # -- harness ---------------------------------------------------------
    def _load_node(self, name: str):
        db_path = str(Path(self._tmp.name) / f"{name}.db")
        os.environ["RUSTCHAIN_DB_PATH"] = db_path
        spec = importlib.util.spec_from_file_location(f"rustchain_{name}", MODULE_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.init_db()
        with sqlite3.connect(db_path) as conn:
            for stmt in EXTRA_SCHEMA:
                conn.execute(stmt)
            conn.commit()
        return mod

    @staticmethod
    def _unpack(resp):
        if isinstance(resp, tuple):
            body, status = resp
            return status, body.get_json()
        return resp.status_code, resp.get_json()

    def _challenge(self, mod):
        with mod.app.test_request_context("/attest/challenge", method="POST", json={}):
            return mod.get_challenge().get_json()["nonce"]

    def _submit(self, mod, payload, **ctx):
        with mod.app.test_request_context(
            "/attest/submit", method="POST", json=payload, **ctx
        ):
            return self._unpack(mod._submit_attestation_impl())

    def _payload(self, mod, miner, **extra):
        payload = {
            "miner": miner,
            "miner_id": f"{miner}-id",
            "report": {"nonce": self._challenge(mod), "commitment": "deadbeef"},
            "device": {"family": "x86_64", "arch": "default", "model": "test-box", "cores": 4},
            "signals": {"hostname": "test-host", "macs": []},
            "fingerprint": FINGERPRINT,
        }
        payload.update(extra)
        return payload

    def _assert_incomplete_with_hint(self, status, body):
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "INCOMPLETE_SIGNATURE")
        self.assertEqual(body["error"], "incomplete_signature")
        message = body["message"]
        # Original sentence is kept so clients matching on it still work.
        self.assertIn("Both signature and public_key are required together", message)
        # ...and it now tells the operator what to do.
        self.assertIn("or neither", message)
        self.assertIn("update", message.lower())

    # -- lone halves -----------------------------------------------------
    def test_lone_signature_rejected_with_hint(self):
        mod = self._load_node("incomplete_lone_sig")
        payload = self._payload(mod, "half-signed-sig-only", signature="ab" * 64)
        self._assert_incomplete_with_hint(*self._submit(mod, payload))

    def test_lone_public_key_rejected_with_hint(self):
        mod = self._load_node("incomplete_lone_pubkey")
        payload = self._payload(mod, "half-signed-key-only", public_key="cd" * 32)
        self._assert_incomplete_with_hint(*self._submit(mod, payload))

    def test_empty_public_key_next_to_signature_is_still_incomplete(self):
        mod = self._load_node("incomplete_empty_pubkey")
        payload = self._payload(
            mod, "half-signed-empty-key", signature="ab" * 64, public_key="  "
        )
        self._assert_incomplete_with_hint(*self._submit(mod, payload))

    def test_sha512_legacy_shape_is_not_tolerated(self):
        """The exact shape the old Windows fallback sent must stay a 400.

        No server-side tolerance: a lone signature never falls through to the
        unsigned path, whatever signature_type it claims.
        """
        mod = self._load_node("incomplete_sha512_legacy")
        payload = self._payload(
            mod,
            "windows_0a1b2c3d",
            signature="ef" * 64,  # 128 hex chars, like hashlib.sha512().hexdigest()
            signature_type="sha512_legacy",
        )
        self._assert_incomplete_with_hint(*self._submit(mod, payload))
        with sqlite3.connect(os.environ["RUSTCHAIN_DB_PATH"]) as conn:
            row = conn.execute(
                "SELECT 1 FROM miner_attest_recent WHERE miner = ?", ("windows_0a1b2c3d",)
            ).fetchone()
        self.assertIsNone(row, "a rejected half-signed attestation must not be recorded")

    # -- log line --------------------------------------------------------
    def test_reject_logs_miner_and_direct_peer_ip_not_forwarded_header(self):
        """Untrusted peer: the logged IP is the socket peer, not a header."""
        mod = self._load_node("incomplete_log_untrusted")
        payload = self._payload(mod, "loop-client-1", signature="ab" * 64)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, _body = self._submit(
                mod,
                payload,
                environ_base={"REMOTE_ADDR": "203.0.113.9"},
                headers={
                    "X-Forwarded-For": "198.51.100.77",
                    "X-Real-IP": "198.51.100.78",
                },
            )
        self.assertEqual(status, 400)
        lines = [l for l in out.getvalue().splitlines() if "INCOMPLETE SIGNATURE" in l]
        self.assertEqual(len(lines), 1, out.getvalue())
        line = lines[0]
        self.assertIn("[ATTEST/SIG]", line)
        self.assertIn("miner=loop-client-1", line)
        self.assertIn("ip=203.0.113.9", line)
        self.assertIn("sent=signature_only", line)
        self.assertNotIn("198.51.100.77", line)
        self.assertNotIn("198.51.100.78", line)
        # The submitted signature material is never echoed into the log.
        self.assertNotIn("ab" * 8, line)

    def test_reject_log_uses_trusted_proxy_real_ip(self):
        """Trusted proxy peer (localhost by default): X-Real-IP is honoured,
        X-Forwarded-For is still ignored."""
        mod = self._load_node("incomplete_log_trusted")
        payload = self._payload(mod, "loop-client-2", public_key="cd" * 32)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, _body = self._submit(
                mod,
                payload,
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={
                    "X-Forwarded-For": "198.51.100.77",
                    "X-Real-IP": "203.0.113.50",
                },
            )
        self.assertEqual(status, 400)
        lines = [l for l in out.getvalue().splitlines() if "INCOMPLETE SIGNATURE" in l]
        self.assertEqual(len(lines), 1, out.getvalue())
        self.assertIn("miner=loop-client-2", lines[0])
        self.assertIn("ip=203.0.113.50", lines[0])
        self.assertIn("sent=public_key_only", lines[0])
        self.assertNotIn("198.51.100.77", lines[0])

    # -- regression: complete / absent pairs -----------------------------
    def test_no_signature_fields_accepted(self):
        mod = self._load_node("incomplete_unsigned_ok")
        status, body = self._submit(mod, self._payload(mod, "unsigned-miner"))
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])

    @unittest.skipUnless(HAVE_NACL, "pynacl not installed")
    def test_valid_canonical_pair_accepted(self):
        mod = self._load_node("incomplete_valid_pair")
        key = nacl.signing.SigningKey.generate()
        payload = self._payload(mod, "signed-miner")
        payload["signature"] = key.sign(_canonical(payload)).signature.hex()
        payload["public_key"] = key.verify_key.encode().hex()
        payload["signature_type"] = "canonical_json"
        status, body = self._submit(mod, payload)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])

    @unittest.skipUnless(HAVE_NACL, "pynacl not installed")
    def test_bad_pair_is_invalid_signature_not_incomplete(self):
        mod = self._load_node("incomplete_bad_pair")
        key = nacl.signing.SigningKey.generate()
        other = nacl.signing.SigningKey.generate()
        payload = self._payload(mod, "bad-pair-miner")
        payload["signature"] = key.sign(_canonical(payload)).signature.hex()
        payload["public_key"] = other.verify_key.encode().hex()  # wrong key
        payload["signature_type"] = "canonical_json"
        status, body = self._submit(mod, payload)
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "INVALID_SIGNATURE")

    # -- contract: what the Windows miner really sends -------------------
    def _load_windows_miner(self, name):
        if WINDOWS_MINER_DIR not in sys.path:
            sys.path.insert(0, WINDOWS_MINER_DIR)
            self.addCleanup(sys.path.remove, WINDOWS_MINER_DIR)
        spec = importlib.util.spec_from_file_location(name, WINDOWS_MINER_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _wire_miner_to_node(self, miner_mod, node_mod, sent):
        """Route the miner's HTTP calls into the node handlers in-process."""
        test = self

        class _Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload
                self.headers = {}
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        def fake_post(url, **kwargs):
            if url.endswith("/attest/challenge"):
                return _Resp(200, {"nonce": test._challenge(node_mod)})
            if url.endswith("/attest/submit"):
                # Round-trip through JSON exactly like requests would.
                body = json.loads(json.dumps(kwargs["json"]))
                sent.append(body)
                status, payload = test._submit(node_mod, body)
                return _Resp(status, payload)
            raise AssertionError(f"unexpected URL {url}")

        miner_mod.requests = type(
            "_Requests", (), {"post": staticmethod(fake_post)}
        )
        miner_mod.FINGERPRINT_AVAILABLE = True
        miner_mod.validate_all_checks = lambda include_rom_check=False: (
            True,
            json.loads(json.dumps(FINGERPRINT["checks"])),
        )

    def _quiet_attest(self, miner):
        miner._build_pow_proof = lambda: None
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return miner.attest()

    def test_windows_miner_without_crypto_is_accepted_by_node(self):
        node_mod = self._load_node("contract_win_unsigned")
        miner_mod = self._load_windows_miner("windows_miner_contract_unsigned")
        miner_mod.CRYPTO_AVAILABLE = False
        sent = []
        self._wire_miner_to_node(miner_mod, node_mod, sent)

        miner = miner_mod.RustChainMiner("RTC1EXAMPLEWALLETADDR")
        ok = self._quiet_attest(miner)

        self.assertTrue(ok, miner.last_attestation_error)
        self.assertEqual(len(sent), 1)
        for field in ("signature", "public_key", "signature_type"):
            self.assertNotIn(field, sent[0])

    @unittest.skipUnless(HAVE_NACL, "pynacl not installed")
    def test_windows_miner_with_crypto_is_accepted_by_node(self):
        node_mod = self._load_node("contract_win_signed")
        miner_mod = self._load_windows_miner("windows_miner_contract_signed")
        # The module shipped next to the Windows miner, loaded by path so a
        # same-named module from another miner directory cannot shadow it.
        crypto_spec = importlib.util.spec_from_file_location(
            "windows_miner_crypto_contract", WINDOWS_MINER_PATH.with_name("miner_crypto.py")
        )
        miner_crypto = importlib.util.module_from_spec(crypto_spec)
        crypto_spec.loader.exec_module(miner_crypto)

        keypair = miner_crypto.generate_keypair()  # in memory, no keystore write
        miner_mod.CRYPTO_AVAILABLE = True
        miner_mod.sign_payload = miner_crypto.sign_payload
        miner_mod.canonical_json = miner_crypto.canonical_json
        miner_mod.get_or_create_keypair = lambda: keypair
        sent = []
        self._wire_miner_to_node(miner_mod, node_mod, sent)

        miner = miner_mod.RustChainMiner(
            miner_crypto.address_from_pubkey(keypair["public_key"])
        )
        ok = self._quiet_attest(miner)

        self.assertTrue(ok, miner.last_attestation_error)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["public_key"], keypair["public_key"])
        self.assertEqual(sent[0]["signature_type"], "canonical_json")
        self.assertTrue(sent[0]["signature"])


if __name__ == "__main__":
    unittest.main()
