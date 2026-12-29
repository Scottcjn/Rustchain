# SPDX-License-Identifier: MIT
"""Named-wallet attestation signing for the Mac miner, incl. the pure-Python signer.

Old PowerPC Macs run named wallets (e.g. "g5-selena-179") and often cannot
install PyNaCl. They must still be able to sign attestations, because nodes
are moving from logging unsigned attestations to rejecting them.
"""
import importlib.util
import json
import os
import pathlib
import stat
import sys
import unittest
from tempfile import TemporaryDirectory

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ed25519_pure  # noqa: E402

try:
    from nacl.signing import SigningKey as NaclSigningKey, VerifyKey
except ImportError:  # pragma: no cover
    NaclSigningKey = VerifyKey = None

MODULE_PATH = HERE / "rustchain_mac_miner_v2.5.py"


def load_miner_module(block_nacl=False):
    saved = {k: sys.modules[k] for k in list(sys.modules) if k == "nacl" or k.startswith("nacl.")}
    if block_nacl:
        for k in saved:
            del sys.modules[k]
        sys.modules["nacl"] = None  # makes `import nacl...` raise ImportError
    try:
        spec = importlib.util.spec_from_file_location("rustchain_mac_miner_v25_named", MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if block_nacl:
            del sys.modules["nacl"]
            sys.modules.update(saved)


class PureSignerTests(unittest.TestCase):
    def test_rfc8032_test_vector_1(self):
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        key = ed25519_pure.SigningKey(seed)
        self.assertEqual(key.verify_key.encode().hex(),
                         "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        self.assertEqual(key.sign(b"").signature.hex(),
                         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")

    def test_rfc8032_test_vector_2(self):
        seed = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
        key = ed25519_pure.SigningKey(seed)
        self.assertEqual(key.verify_key.encode().hex(),
                         "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
        self.assertEqual(key.sign(bytes([0x72])).signature.hex(),
                         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")

    @unittest.skipIf(NaclSigningKey is None, "PyNaCl unavailable")
    def test_matches_pynacl(self):
        for n in range(40):
            seed, msg = os.urandom(32), os.urandom(n * 7)
            self.assertEqual(ed25519_pure.SigningKey(seed).sign(msg).signature,
                             NaclSigningKey(seed).sign(msg).signature)

    def test_rejects_short_seed(self):
        with self.assertRaises(ValueError):
            ed25519_pure.SigningKey(b"\x00" * 31)


class AttestKeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "attest_keys")
        self.mod = load_miner_module()

    def tearDown(self):
        self.tmp.cleanup()

    def test_created_once_owner_only_then_reused(self):
        k1, pub1, path = self.mod._load_or_create_attest_key("g5-selena-179", key_dir=self.dir)
        self.assertTrue(k1)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        k2, pub2, path2 = self.mod._load_or_create_attest_key("g5-selena-179", key_dir=self.dir)
        self.assertEqual((pub1, path), (pub2, path2))

    def test_rtc_wallet_gets_no_attest_key(self):
        self.assertEqual(self.mod._load_or_create_attest_key("RTC" + "a" * 40, key_dir=self.dir),
                         (None, None, None))

    def test_each_wallet_has_its_own_key(self):
        _, a, _ = self.mod._load_or_create_attest_key("wallet-a", key_dir=self.dir)
        _, b, _ = self.mod._load_or_create_attest_key("wallet-b", key_dir=self.dir)
        self.assertNotEqual(a, b)

    def test_file_for_another_wallet_is_refused(self):
        _, _, path = self.mod._load_or_create_attest_key("wallet-a", key_dir=self.dir)
        data = json.load(open(path))
        data["wallet"] = "wallet-b"
        json.dump(data, open(path, "w"))
        with self.assertRaisesRegex(ValueError, "another wallet"):
            self.mod._load_or_create_attest_key("wallet-a", key_dir=self.dir)

    def test_tampered_public_key_is_refused(self):
        _, _, path = self.mod._load_or_create_attest_key("wallet-a", key_dir=self.dir)
        data = json.load(open(path))
        data["public_key_hex"] = "00" * 32
        json.dump(data, open(path, "w"))
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.mod._load_or_create_attest_key("wallet-a", key_dir=self.dir)

    def test_path_cannot_escape_key_dir(self):
        path = self.mod._attest_key_path("../../etc/x", key_dir=self.dir)
        self.assertEqual(os.path.dirname(path), self.dir)


class FallbackTests(unittest.TestCase):
    def test_without_pynacl_the_pure_signer_is_used(self):
        mod = load_miner_module(block_nacl=True)
        self.assertTrue(mod.SIGNING_AVAILABLE)
        self.assertEqual(mod.SIGNING_BACKEND, "pure-python")


class _Resp(object):
    def __init__(self, body):
        self.status_code = 200
        self._body = body
        self.headers = {}

    def json(self):
        return self._body


class _Transport(object):
    def __init__(self):
        self.posts = []

    def post(self, path, json=None, timeout=None):
        self.posts.append((path, json))
        if path == "/attest/challenge":
            return _Resp({"nonce": "ab" * 32})
        return _Resp({"ok": True})


@unittest.skipIf(VerifyKey is None, "PyNaCl unavailable (needed to verify like the node)")
class EndToEndTests(unittest.TestCase):
    """The submitted attestation verifies exactly the way the node verifies it."""

    def _miner(self, mod, wallet, tmpdir):
        m = mod.MacMiner.__new__(mod.MacMiner)
        m.wallet = wallet
        m.miner_id = "g5-hardware-id"
        m.signing_key = None
        m.signing_pubkey_hex = None
        m.attest_key, m.attest_pubkey_hex, _ = mod._load_or_create_attest_key(wallet, key_dir=tmpdir)
        m.hw_info = {"family": "PowerPC", "arch": "G5", "model": "PowerMac7,3", "cpu": "PowerPC G5",
                     "cores": 2, "memory_gb": 8, "serial": "G8X", "mac": "00:0a:95:a7:de:98",
                     "macs": ["00:0a:95:a7:de:98"], "hostname": "g5"}
        m.fingerprint_data = {}
        m.fingerprint_passed = False
        m.transport = _Transport()
        m._attest_submissions = []
        m._last_attest_retry_after = None
        m.attestation_valid_until = 0
        m._attest_failures = 0
        return m

    def _check(self, block_nacl):
        mod = load_miner_module(block_nacl=block_nacl)
        mod.collect_entropy = lambda: {"variance_ns": 12.5, "samples": 8}
        mod.FINGERPRINT_AVAILABLE = False
        with TemporaryDirectory() as tmp:
            m = self._miner(mod, "g5-selena-179", tmp)
            m.attest()
        path, data = m.transport.posts[-1]
        self.assertEqual(path, "/attest/submit")
        self.assertEqual(data["signature_type"], "canonical_json")
        self.assertEqual(data["miner"], "g5-selena-179")
        self.assertEqual(data["miner_id"], "g5-hardware-id")  # named wallet keeps hardware id
        # Same reconstruction as the node: drop the three fields added after signing.
        signed = {k: v for k, v in data.items() if k not in ("signature", "signature_type", "public_key")}
        msg = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode("utf-8")
        VerifyKey(bytes.fromhex(data["public_key"])).verify(msg, bytes.fromhex(data["signature"]))

    def test_named_wallet_attestation_verifies_with_pynacl(self):
        self._check(block_nacl=False)

    def test_named_wallet_attestation_verifies_with_pure_signer(self):
        self._check(block_nacl=True)


if __name__ == "__main__":
    unittest.main()
