#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Tests for the engine pin and the attestation step of the BCOS action.

The attestation tests send the action's payload to the real node handlers
(node/bcos_routes.py) through Flask's test client, so a mismatch between the
action and the node's contract fails here.
"""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "node"))

import anchor  # noqa: E402
import fetch_engine  # noqa: E402
import main as action_main  # noqa: E402

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

try:
    from flask import Flask
    from nacl.signing import SigningKey  # noqa: F401
    from bcos_routes import init_bcos_table, register_bcos_routes
    HAVE_NODE = True
except ImportError:  # pragma: no cover - optional test dependencies
    HAVE_NODE = False

SEED = "11" * 32
ADMIN = "test-admin-key"


def engine_report(tmp: Path) -> dict:
    """A report produced by the real tools/bcos_engine.py on a tiny repo."""
    spec = importlib.util.spec_from_file_location("bcos_engine_t", REPO / "tools" / "bcos_engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = tmp / "repo"
    repo.mkdir()
    (repo / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    (repo / "a.py").write_text("# SPDX-License-Identifier: MIT\nx = 1\n", encoding="utf-8")
    # No scanners or network in tests: every external command reports "not found".
    with patch.object(module, "_run_cmd", return_value=(-1, "", "command not found")):
        report = module.BCOSEngine(str(repo), tier="L0", commit_sha="a" * 40).run_all()
    report["repo_name"] = "example/repo"
    stripped = {k: v for k, v in report.items() if k not in ("cert_id", "commitment")}
    from hashlib import blake2b
    commitment = blake2b(
        json.dumps(stripped, sort_keys=True, separators=(",", ":")).encode(), digest_size=32
    ).hexdigest()
    report["commitment"] = commitment
    report["cert_id"] = f"BCOS-{commitment[:8]}"
    return report


class TestFetchEngine(unittest.TestCase):
    def test_ref_must_be_full_commit_sha(self):
        self.assertEqual(fetch_engine.validate_ref("A" * 40), "a" * 40)
        for bad in ("main", "v1", "a" * 39, "a" * 41, "", "g" * 40, "../../x"):
            with self.assertRaises(ValueError):
                fetch_engine.validate_ref(bad)

    def test_digest_enforced_when_given(self):
        data = b"print('x')\n"
        digest = fetch_engine.check_digest(data, "")
        self.assertEqual(fetch_engine.check_digest(data, digest), digest)
        with self.assertRaises(ValueError):
            fetch_engine.check_digest(data, "0" * 64)
        with self.assertRaises(ValueError):
            fetch_engine.validate_sha256("xyz")

    def test_main_writes_file_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "e" / "bcos_engine.py"
            env = {"INPUT_ENGINE_REF": "b" * 40, "BCOS_ENGINE_DEST": str(dest), "INPUT_ENGINE_SHA256": ""}
            with patch.dict(os.environ, env), patch.object(fetch_engine, "download", return_value=b"x = 1\n"):
                self.assertEqual(fetch_engine.main(), 0)
            self.assertEqual(dest.read_bytes(), b"x = 1\n")
            dest.unlink()
            env["INPUT_ENGINE_SHA256"] = "0" * 64
            with patch.dict(os.environ, env), patch.object(fetch_engine, "download", return_value=b"x = 1\n"):
                self.assertEqual(fetch_engine.main(), 1)
            self.assertFalse(dest.exists())
            env.update(INPUT_ENGINE_SHA256="", INPUT_ENGINE_REF="main")
            with patch.dict(os.environ, env), patch.object(fetch_engine, "download") as dl:
                self.assertEqual(fetch_engine.main(), 1)
                dl.assert_not_called()


class TestEngineLoading(unittest.TestCase):
    def test_default_is_minimal_scanner(self):
        with patch.dict(os.environ, {"BCOS_ENGINE_PATH": ""}):
            self.assertIsInstance(action_main.load_bcos_engine(), action_main.MinimalBCOSScanner)

    def test_explicit_engine_is_loaded(self):
        with patch.dict(os.environ, {"BCOS_ENGINE_PATH": str(REPO / "tools" / "bcos_engine.py")}):
            self.assertTrue(hasattr(action_main.load_bcos_engine(), "BCOSEngine"))

    def test_explicit_engine_missing_does_not_fall_back(self):
        with patch.dict(os.environ, {"BCOS_ENGINE_PATH": "/nonexistent/bcos_engine.py"}):
            with self.assertRaises(FileNotFoundError):
                action_main.load_bcos_engine()

    def test_outputs_reject_newlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}):
                with self.assertRaises(ValueError):
                    action_main.set_github_output({"cert_id": "x\ninjected=1"})


@unittest.skipIf(yaml is None, "PyYAML not installed")
class TestActionYaml(unittest.TestCase):
    def setUp(self):
        self.text = (HERE / "action.yml").read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)

    def test_existing_inputs_and_outputs_kept(self):
        for name in ("tier", "reviewer", "node-url", "repo-path", "commit-sha",
                     "github-token", "post-comment", "anchor-on-merge"):
            self.assertIn(name, self.doc["inputs"])
        for name in ("trust_score", "cert_id", "tier_met", "report-json", "commitment"):
            self.assertIn(name, self.doc["outputs"])
        self.assertEqual(self.doc["inputs"]["engine-ref"]["default"], "")
        self.assertEqual(self.doc["inputs"]["rtc-admin-key"]["default"], "")

    def test_no_expression_is_interpolated_into_a_shell_script(self):
        for step in self.doc["runs"]["steps"]:
            self.assertNotIn("${{", step.get("run", ""), step.get("name"))

    def test_comment_runs_once_from_its_own_step(self):
        scan = next(s for s in self.doc["runs"]["steps"] if s.get("id") == "bcos-scan")
        self.assertEqual(scan["env"]["BCOS_SEPARATE_STEPS"], "1")


class TestAnchorUnits(unittest.TestCase):
    def test_node_url_must_be_https_or_localhost(self):
        self.assertEqual(anchor.validate_node_url("https://rustchain.org/"), "https://rustchain.org")
        self.assertEqual(anchor.validate_node_url("http://localhost:8099"), "http://localhost:8099")
        for bad in ("http://rustchain.org", "ftp://x", "", "rustchain.org", "https://"):
            with self.assertRaises(ValueError):
                anchor.validate_node_url(bad)

    def test_no_keys_means_no_request(self):
        calls = []
        rc = anchor.run({"REPORT_PATH": "/x"}, post=lambda *a: calls.append(a) or (200, {}))
        self.assertEqual((rc, calls), (0, []))

    def test_minimal_scanner_report_is_not_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text(json.dumps({"cert_id": "BCOS-1", "commitment": "c"}), encoding="utf-8")
            calls = []
            rc = anchor.run({"REPORT_PATH": str(path), "BCOS_SIGNING_KEY": SEED},
                            post=lambda *a: calls.append(a) or (200, {}))
            self.assertEqual((rc, calls), (0, []))

    def test_bad_key_or_plain_http_node_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text(json.dumps({"cert_id": "BCOS-1", "commitment": "c", "engine_version": "2"}),
                            encoding="utf-8")
            calls = []
            post = lambda *a: calls.append(a) or (200, {})  # noqa: E731
            self.assertEqual(anchor.run({"REPORT_PATH": str(path), "BCOS_SIGNING_KEY": "abc"}, post=post), 1)
            self.assertEqual(anchor.run({"REPORT_PATH": str(path), "BCOS_SIGNING_KEY": SEED,
                                         "INPUT_NODE_URL": "http://evil.example"}, post=post), 1)
            self.assertEqual(calls, [])


@unittest.skipUnless(HAVE_NODE, "flask/pynacl/node routes not importable")
class TestAttestAgainstNodeRoutes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        db = self.tmp / "t.db"
        with sqlite3.connect(db) as conn:
            init_bcos_table(conn)
            conn.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY, ts INTEGER, epoch INTEGER, "
                         "miner_id TEXT, delta_i64 INTEGER, reason TEXT)")
        app = Flask(__name__)
        register_bcos_routes(app, str(db))
        self.client = app.test_client()
        self.db = db
        self.report = engine_report(self.tmp)
        self.report_path = self.tmp / "report.json"
        self.report_path.write_text(json.dumps(self.report), encoding="utf-8")
        self._env = patch.dict(os.environ, {"RC_ADMIN_KEY": ADMIN})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def post(self, url, payload, admin_key=""):
        path = url.split("https://node.test", 1)[1]
        headers = {"X-Admin-Key": admin_key} if admin_key else {}
        resp = self.client.post(path, json=payload, headers=headers)
        return resp.status_code, (resp.get_json() or {})

    def env(self, **extra):
        base = {"INPUT_NODE_URL": "https://node.test", "REPORT_PATH": str(self.report_path)}
        base.update(extra)
        return base

    def stored(self):
        with sqlite3.connect(self.db) as conn:
            return conn.execute(
                "SELECT cert_id, signer_pubkey, anchor_tx FROM bcos_attestations").fetchall()

    def test_signed_attest_is_accepted_without_admin_key(self):
        self.assertEqual(anchor.run(self.env(BCOS_SIGNING_KEY=SEED), post=self.post), 0)
        rows = self.stored()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], self.report["cert_id"])
        self.assertEqual(len(rows[0][1]), 64)
        self.assertIsNone(rows[0][2])  # attested, not anchored
        verify = self.client.get(f"/bcos/verify/{self.report['cert_id']}").get_json()
        self.assertTrue(verify["ok"] and verify["verified"])
        self.assertTrue(verify["commitment_valid"] and verify["signature_valid"])

    def test_unsigned_attest_is_refused_by_the_node(self):
        status, body = self.post("https://node.test/bcos/attest", anchor.build_attest_payload(self.report))
        self.assertEqual(status, 401)
        self.assertEqual(self.stored(), [])

    def test_anchor_route_refuses_a_signature_only_caller(self):
        self.assertEqual(anchor.run(self.env(BCOS_SIGNING_KEY=SEED), post=self.post), 0)
        status, _ = self.post("https://node.test/api/v1/bcos/anchor", {"cert_id": self.report["cert_id"]})
        self.assertEqual(status, 401)

    def test_operator_key_attests_and_anchors(self):
        self.assertEqual(anchor.run(self.env(RTC_ADMIN_KEY=ADMIN), post=self.post), 0)
        rows = self.stored()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0][2])

    def test_second_run_for_same_cert_succeeds(self):
        self.assertEqual(anchor.run(self.env(BCOS_SIGNING_KEY=SEED), post=self.post), 0)
        self.assertEqual(anchor.run(self.env(BCOS_SIGNING_KEY=SEED), post=self.post), 0)
        self.assertEqual(len(self.stored()), 1)

    def test_tampered_report_is_rejected(self):
        tampered = dict(self.report, trust_score=100)
        self.report_path.write_text(json.dumps(tampered), encoding="utf-8")
        self.assertEqual(anchor.run(self.env(BCOS_SIGNING_KEY=SEED), post=self.post), 1)
        self.assertEqual(self.stored(), [])


class TestScriptsCompile(unittest.TestCase):
    def test_scripts_compile(self):
        for name in ("main.py", "anchor.py", "fetch_engine.py", "post_comment.py"):
            proc = subprocess.run([sys.executable, "-m", "py_compile", str(HERE / name)],
                                  capture_output=True, text=True,
                                  env=dict(os.environ, PYTHONPYCACHEPREFIX=tempfile.gettempdir()))
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
