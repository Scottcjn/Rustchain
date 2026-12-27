# SPDX-License-Identifier: MIT
"""tools/catalog_provider against a fake in-memory catalog.

No network, no cryptography, no node: the daemon takes an injected client
factory, clock and sleep function, so the full lifecycle — poll, lease,
work, deliver, accept, payment confirmed — runs in-process. The fake
client mirrors the catalog's documented rules where they matter: a
deliverable hash cannot be reused on two live orders (409), orders move
requested -> delivered -> accepted, and payment state moves
none -> pending -> confirmed only after acceptance.

Runnable with pytest or plain unittest:
    python -m pytest tools/catalog_provider/tests -q
    python -m unittest discover -s tools/catalog_provider/tests
"""

import hashlib
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from catalog_provider.daemon import ProviderConfig, ProviderDaemon
from catalog_provider.docs_lint_worker import (
    DocsLintWorker, urllib_fetcher, validate_fetch_url)
from catalog_provider.state import InstanceLock, StateError, StateStore
from catalog_provider.worker import WorkerError

SECRET_SENTINEL = "c0ffee" * 10 + "deadbeef"  # stands in for key material


class FakeCatalogError(Exception):
    """Mimics catalog_cli.CatalogError's interface (message + .status)."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class FakeCatalog:
    """In-memory /catalog with the server's hash-uniqueness rule."""

    def __init__(self):
        self.orders = {}          # id -> order dict (server view)
        self.deliver_calls = []   # (order_id, hash)
        self.live_hashes = {}     # hash -> order_id
        self.fail_next = None     # exception to raise on next my_orders
        self.deliver_error = None  # exception to raise on next deliver

    def add_order(self, order_id, buyer="bcn_buyer1", note="# Title\n\nBody.\n",
                  listing_id="lst_1", category="docs"):
        self.orders[order_id] = {
            "id": order_id, "listing_id": listing_id, "category": category,
            "buyer": buyer, "note": note, "status": "requested",
            "deliverable_hash": None, "payment": {"state": None, "tx_hash": None},
        }

    def my_orders(self, role="buyer", status=None):
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        rows = [dict(o) for o in self.orders.values()
                if status is None or o["status"] == status]
        return {"orders": rows}

    def get_order(self, order_id, signed=True):
        return dict(self.orders[order_id])

    def deliver(self, order_id, deliverable_hash, deliverable_uri=None):
        if self.deliver_error is not None:
            exc, self.deliver_error = self.deliver_error, None
            raise exc
        self.deliver_calls.append((order_id, deliverable_hash))
        owner = self.live_hashes.get(deliverable_hash)
        if owner is not None and owner != order_id:
            raise FakeCatalogError(
                "deliverable_hash already used on a live order", status=409)
        order = self.orders[order_id]
        if order["status"] != "requested":
            raise FakeCatalogError("order is not requested", status=409)
        order["status"] = "delivered"
        order["deliverable_hash"] = deliverable_hash
        self.live_hashes[deliverable_hash] = order_id
        return {"ok": True}

    # buyer-side helpers (tests drive the other party)
    def buyer_accept(self, order_id, pay_state="pending"):
        self.orders[order_id]["status"] = "accepted"
        self.orders[order_id]["payment"] = {"state": pay_state, "tx_hash": "tx1"}

    def confirm_payment(self, order_id):
        self.orders[order_id]["payment"] = {"state": "confirmed", "tx_hash": "tx1"}


class CountingWorker(DocsLintWorker):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.runs = 0

    def run(self, order):
        self.runs += 1
        return super().run(order)


class DaemonTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.clock = [1_000_000.0]
        self.sleeps = []
        self.catalog = FakeCatalog()
        self.worker = CountingWorker()
        self.config = ProviderConfig(
            category="docs",
            state_path=str(root / "state.json"),
            out_dir=str(root / "out"),
            status_path=str(root / "status.json"),
            kill_switch_path=str(root / "STOP"),
            poll_interval_s=30, lease_ttl_s=600, max_orders_per_cycle=2,
            min_api_interval_s=1.0, backoff_base_s=5, backoff_max_s=60)
        self.root = root

    def tearDown(self):
        for daemon in getattr(self, "_daemons", []):
            daemon.close()  # release the single-instance lock
        self.tmp.cleanup()

    def make_daemon(self, worker=None, owner="owner-a"):
        daemon = ProviderDaemon(
            self.config, client_factory=lambda: self.catalog,
            worker=worker or self.worker,
            now_fn=lambda: self.clock[0],
            sleep_fn=lambda s: (self.sleeps.append(s),
                                self.clock.__setitem__(0, self.clock[0] + s)),
            owner_id=owner)
        self._daemons = getattr(self, "_daemons", []) + [daemon]
        return daemon

    def advance(self, seconds):
        self.clock[0] += seconds


class TestHappyPath(DaemonTestBase):
    def test_poll_work_deliver_and_sha256(self):
        self.catalog.add_order("ord_1")
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertEqual(summary["delivered"], 1)
        self.assertEqual(len(self.catalog.deliver_calls), 1)
        order_id, digest = self.catalog.deliver_calls[0]
        self.assertEqual(order_id, "ord_1")
        artifact = (self.root / "out" / "ord_1.md").read_bytes()
        self.assertEqual(digest, hashlib.sha256(artifact).hexdigest())
        self.assertEqual(self.catalog.orders["ord_1"]["deliverable_hash"], digest)
        rec = daemon.state.get("ord_1")
        self.assertEqual(rec["status"], "delivered")
        self.assertEqual(rec["deliverable_sha256"], digest)
        self.assertIn(b"# Docs lint report", artifact)

    def test_restart_never_double_delivers(self):
        self.catalog.add_order("ord_1")
        first = self.make_daemon()
        first.run_once()
        first.close()  # process exit releases the single-instance lock
        # Fresh daemon, same state dir: the order is delivered server-side
        # and locally; a second cycle must not deliver again.
        daemon2 = self.make_daemon(owner="owner-b")
        daemon2.run_once()
        self.assertEqual(len(self.catalog.deliver_calls), 1)
        self.assertEqual(self.worker.runs, 1)

    def test_crash_after_checkpoint_delivers_recorded_hash(self):
        # Simulate: worker ran, deliverable + hash checkpointed, crash
        # before /deliver. On restart the daemon must deliver the recorded
        # hash WITHOUT re-running the worker.
        self.catalog.add_order("ord_1")
        daemon = self.make_daemon()
        artifact = b"# report\n"
        out = self.root / "out" / "ord_1.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(artifact)
        digest = hashlib.sha256(artifact).hexdigest()
        daemon.state.ensure("ord_1", buyer="bcn_buyer1")
        daemon.state.transition("ord_1", "worked", deliverable_sha256=digest,
                                deliverable_path=str(out))
        daemon.run_once()
        self.assertEqual(self.worker.runs, 0)
        self.assertEqual(self.catalog.deliver_calls, [("ord_1", digest)])

    def test_worker_failure_marks_failed_and_continues(self):
        self.catalog.add_order("ord_bad", note="")
        self.catalog.add_order("ord_good")
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["delivered"], 1)
        self.assertEqual(daemon.state.get("ord_bad")["status"], "failed")


class TestLeases(DaemonTestBase):
    def test_expired_lease_reclaimed_and_order_reworked(self):
        self.catalog.add_order("ord_1")
        store = StateStore(Path(self.config.state_path),
                           now_fn=lambda: self.clock[0])
        store.ensure("ord_1", buyer="bcn_buyer1")
        self.assertTrue(store.acquire_lease("ord_1", "crashed-owner", 60))
        self.advance(61)  # lease expires; owner never heartbeats again
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertEqual(summary["reclaimed"], 1)
        self.assertEqual(summary["delivered"], 1)

    def test_live_lease_blocks_other_owner(self):
        self.catalog.add_order("ord_1")
        store = StateStore(Path(self.config.state_path),
                           now_fn=lambda: self.clock[0])
        store.ensure("ord_1", buyer="bcn_buyer1")
        store.acquire_lease("ord_1", "other-owner", 600)
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertEqual(summary["delivered"], 0)
        self.assertEqual(len(self.catalog.deliver_calls), 0)

    def test_heartbeat_extends_lease(self):
        store = StateStore(Path(self.config.state_path),
                           now_fn=lambda: self.clock[0])
        store.ensure("ord_1")
        store.acquire_lease("ord_1", "me", 60)
        self.advance(50)
        self.assertTrue(store.heartbeat("ord_1", "me", 60))
        self.advance(50)  # 100s since acquire, 50s since heartbeat
        self.assertEqual(store.reclaim_expired(), [])
        self.advance(11)  # now past the extended expiry
        self.assertEqual(store.reclaim_expired(), ["ord_1"])

    def test_corrupt_state_fails_closed(self):
        Path(self.config.state_path).write_text("{not json", encoding="utf-8")
        with self.assertRaises(StateError):
            self.make_daemon()


class TestSafety(DaemonTestBase):
    def test_kill_switch_stops_before_any_api_call(self):
        self.catalog.add_order("ord_1")
        Path(self.config.kill_switch_path).write_text("stop", encoding="utf-8")
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertTrue(summary["stopped"])
        self.assertEqual(len(self.catalog.deliver_calls), 0)
        self.assertEqual(self.worker.runs, 0)

    def test_max_orders_per_cycle_caps_batch(self):
        # The daemon is sequential; the cap is orders worked per cycle
        # (the old max_concurrent counted live leases, which were always
        # released synchronously, so it never actually capped anything).
        for i in range(3):
            self.catalog.add_order(f"ord_{i}", buyer=f"bcn_b{i}")
        self.config.max_orders_per_cycle = 1
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertEqual(summary["delivered"], 1)
        summary = daemon.run_once()  # next cycle picks up the next order
        self.assertEqual(summary["delivered"], 1)
        self.assertEqual(len(self.catalog.deliver_calls), 2)

    def test_rate_limit_spaces_api_calls(self):
        self.catalog.add_order("ord_1")
        self.config.min_api_interval_s = 2.0
        daemon = self.make_daemon()
        daemon.run_once()  # my_orders + deliver = at least 2 spaced calls
        self.assertTrue(any(s >= 2.0 for s in self.sleeps),
                        f"expected a >=2s rate-limit sleep, got {self.sleeps}")

    def test_backoff_on_429_then_recovers(self):
        self.catalog.add_order("ord_1")
        self.catalog.fail_next = FakeCatalogError("slow down", status=429)
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertTrue(summary["backing_off"])
        self.assertEqual(summary["delivered"], 0)
        self.advance(10)  # past the 5s base backoff
        summary = daemon.run_once()
        self.assertEqual(summary["delivered"], 1)

    def test_hash_conflict_parks_order_not_crash(self):
        # Another live order already holds the hash our worker produces.
        self.catalog.add_order("ord_1")
        expected = self.worker.run(self.catalog.orders["ord_1"])
        digest = hashlib.sha256(expected).hexdigest()
        self.catalog.live_hashes[digest] = "ord_other"
        daemon = self.make_daemon()
        summary = daemon.run_once()  # must not raise
        self.assertEqual(summary["hash_conflicts"], 1)
        self.assertEqual(daemon.state.get("ord_1")["status"], "hash_conflict")

    def test_already_delivered_reconciles(self):
        # /deliver response lost: server has it, client sees an error.
        self.catalog.add_order("ord_1")
        real_deliver = self.catalog.deliver

        def flaky(order_id, digest, uri=None):
            real_deliver(order_id, digest, uri)
            raise FakeCatalogError("connection reset", status=503)

        self.catalog.deliver = flaky
        daemon = self.make_daemon()
        summary = daemon.run_once()
        # 503 backs off this cycle; next cycle reconciles via get_order.
        self.advance(10)
        summary = daemon.run_once()
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")
        self.assertEqual(len(self.catalog.deliver_calls), 1)

    def test_secret_never_in_logs_state_or_status(self):
        # Key material lives only inside the production client; the daemon
        # must never emit it. Seed the sentinel where a careless
        # implementation might leak it (env-like config noise, order note)
        # and assert it appears in no output artifact.
        self.catalog.add_order("ord_1", note=f"# Title\n\n{SECRET_SENTINEL}\n")
        daemon = self.make_daemon()
        with self.assertLogs("catalog_provider", level="DEBUG") as logs:
            daemon.run_once()
            self.catalog.buyer_accept("ord_1")
            self.catalog.confirm_payment("ord_1")
            daemon.run_once()
        joined_logs = "\n".join(logs.output)
        state_text = Path(self.config.state_path).read_text(encoding="utf-8")
        status_text = Path(self.config.status_path).read_text(encoding="utf-8")
        for artifact_name, text in (("logs", joined_logs), ("state", state_text),
                                    ("status", status_text)):
            self.assertNotIn(SECRET_SENTINEL, text, artifact_name)
        # And the daemon source never touches key material at all.
        daemon_src = (Path(__file__).resolve().parents[1] / "daemon.py") \
            .read_text(encoding="utf-8")
        self.assertNotIn("private_key", daemon_src)
        self.assertNotIn("sign_message", daemon_src)


class TestPaymentWatch(DaemonTestBase):
    def test_pending_then_confirmed_and_status_counts_only(self):
        self.catalog.add_order("ord_1", buyer="bcn_alice")
        self.catalog.add_order("ord_2", buyer="bcn_bob")
        daemon = self.make_daemon()
        daemon.run_once()
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")

        self.catalog.buyer_accept("ord_1", pay_state="pending")
        daemon.run_once()
        rec = daemon.state.get("ord_1")
        self.assertEqual(rec["status"], "accepted")
        self.assertEqual(rec["payment"]["state"], "pending")

        self.catalog.confirm_payment("ord_1")
        summary = daemon.run_once()
        self.assertEqual(summary["paid"], 1)
        rec = daemon.state.get("ord_1")
        self.assertEqual(rec["status"], "paid")
        self.assertEqual(rec["payment"]["memo"], "svc:ord_1")
        self.assertEqual(rec["payment"]["tx_hash"], "tx1")

        status = json.loads(Path(self.config.status_path).read_text())
        self.assertEqual(status["orders_delivered"], 2)
        self.assertEqual(status["orders_accepted"], 1)
        self.assertEqual(status["orders_paid"], 1)
        self.assertEqual(status["distinct_paying_buyers"], 1)
        # Counts only: no RTC amounts, prices or totals anywhere.
        for key in status:
            self.assertNotIn("rtc", key.lower())
            self.assertNotIn("price", key.lower())
            self.assertNotIn("total", key.lower())
        self.assertNotIn("amount", json.dumps(status).lower())

    def test_accepted_without_payment_object_is_counted_not_silent(self):
        # Regression (falsegreen FG005): `order.get("payment") or {}` made
        # a missing payment object indistinguishable from a real unpaid
        # state. The cycle summary must surface the anomaly.
        self.catalog.add_order("ord_1")
        daemon = self.make_daemon()
        daemon.run_once()
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")
        self.catalog.orders["ord_1"]["status"] = "accepted"
        self.catalog.orders["ord_1"]["payment"] = None
        summary = daemon.run_once()
        self.assertEqual(summary["payment_missing"], 1)
        self.assertEqual(summary["paid"], 0)
        self.assertNotEqual(daemon.state.get("ord_1")["status"], "paid")

    def test_payment_watch_5xx_surfaces_backoff_in_summary(self):
        # Regression (falsegreen FG001): the 429/5xx branch returned from
        # inside the except handler, so a backed-off watch looked like a
        # clean cycle. The summary must carry the failure.
        self.catalog.add_order("ord_1")
        daemon = self.make_daemon()
        daemon.run_once()
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")

        def boom(order_id, signed=True):
            raise FakeCatalogError("catalog down", status=503)

        self.catalog.get_order = boom
        summary = daemon.run_once()
        self.assertTrue(summary["backing_off"])
        self.assertIn("catalog down", summary["payment_watch_error"] or "")
        self.assertEqual(summary["paid"], 0)

    def test_rejected_order_is_terminal(self):
        self.catalog.add_order("ord_1")
        daemon = self.make_daemon()
        daemon.run_once()
        self.catalog.orders["ord_1"]["status"] = "rejected"
        daemon.run_once()
        self.assertEqual(daemon.state.get("ord_1")["status"], "rejected")
        daemon.run_once()  # stays terminal, never redelivered
        self.assertEqual(len(self.catalog.deliver_calls), 1)


class TestDocsLintWorker(unittest.TestCase):
    def setUp(self):
        self.worker = DocsLintWorker()

    def lint_rules(self, text):
        return {(line, rule) for line, rule, _ in self.worker.lint(text)}

    def test_clean_document_has_no_findings(self):
        text = "# Title\n\n## Section\n\nSome [link](https://example.org) text.\n"
        self.assertEqual(self.worker.lint(text), [])

    def test_heading_skip_and_multiple_h1(self):
        rules = self.lint_rules("# A\n\n### Deep\n\n# B\n")
        self.assertIn((3, "heading-skip"), rules)
        self.assertIn((5, "multiple-h1"), rules)

    def test_trailing_whitespace_and_line_length(self):
        text = "# A\n\nline with trailing space \n" + "x" * 120 + "\n"
        rules = self.lint_rules(text)
        self.assertIn((3, "trailing-whitespace"), rules)
        self.assertIn((4, "line-length"), rules)

    def test_unbalanced_fence_and_code_not_linted(self):
        text = "# A\n\n```python\nx = 1  \n"  # trailing ws inside code: ignored
        rules = self.lint_rules(text)
        self.assertIn((3, "fence-unbalanced"), rules)
        self.assertNotIn((4, "trailing-whitespace"), rules)

    def test_link_problems(self):
        text = ("# A\n\n[empty]() [unclosed](http://x\n"
                "![](img.png) [anchor](#missing)\n")
        rules = {rule for _, rule, _ in self.worker.lint(text)}
        self.assertIn("link-empty-target", rules)
        self.assertIn("link-unclosed", rules)
        self.assertIn("image-alt", rules)
        self.assertIn("anchor-missing", rules)

    def test_deterministic_and_order_specific(self):
        order = {"id": "ord_1", "note": "# A\n\ntext\n"}
        first = self.worker.run(order)
        self.assertEqual(first, self.worker.run(order))
        other = self.worker.run({"id": "ord_2", "note": "# A\n\ntext\n"})
        self.assertNotEqual(first, other)  # distinct hash per order

    def test_empty_note_and_unfetched_url_raise(self):
        with self.assertRaises(WorkerError):
            self.worker.run({"id": "o", "note": ""})
        with self.assertRaises(WorkerError):
            self.worker.run({"id": "o", "note": "https://example.org/README.md"})

    def test_fetcher_path(self):
        worker = DocsLintWorker(fetcher=lambda url: b"# Fetched\n\nok\n")
        out = worker.run({"id": "o", "note": "repo: acme/widgets path: GUIDE.md"})
        self.assertIn(b"acme/widgets/GUIDE.md", out)
        self.assertIn(b"Findings: 0", out)


class TestStateStore(unittest.TestCase):
    def test_atomic_save_leaves_no_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            store.ensure("ord_1")
            store.transition("ord_1", "delivered")
            leftovers = [p.name for p in Path(tmp).iterdir()
                         if p.name != "state.json"]
            self.assertEqual(leftovers, [])
            reloaded = StateStore(path)
            self.assertEqual(reloaded.get("ord_1")["status"], "delivered")
            self.assertTrue(reloaded.get("ord_1")["history"])



class TestCrashExpiryReconcile(DaemonTestBase):
    """Review regression: crash -> lease expiry -> reconcile.

    reclaim_expired used to move a checkpointed `worked` order back to
    `pending`, where _reconcile_worked (scans `worked`) and the payment
    watch (scans delivered/accepted) never saw it again — the stranded
    order this PR exists to prevent.
    """

    def _crash_after_checkpoint(self, order_id="ord_1", server_delivered=True):
        self.catalog.add_order(order_id)
        artifact = b"# report\n"
        out = self.root / "out" / f"{order_id}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(artifact)
        digest = hashlib.sha256(artifact).hexdigest()
        store = StateStore(Path(self.config.state_path),
                           now_fn=lambda: self.clock[0])
        store.ensure(order_id, buyer="bcn_buyer1")
        store.acquire_lease(order_id, "crashed-owner", 60)
        store.transition(order_id, "worked", deliverable_sha256=digest,
                         deliverable_path=str(out))
        if server_delivered:
            # /deliver landed before the crash; the response was lost.
            self.catalog.orders[order_id]["status"] = "delivered"
            self.catalog.orders[order_id]["deliverable_hash"] = digest
            self.catalog.live_hashes[digest] = order_id
        return digest

    def test_crash_expiry_reconcile_already_delivered_then_paid(self):
        digest = self._crash_after_checkpoint(server_delivered=True)
        self.advance(61)  # lease expires with the owner gone
        daemon = self.make_daemon(owner="owner-b")
        summary = daemon.run_once()
        self.assertEqual(summary["reclaimed"], 1)
        # Reconciled, not stranded in pending and not redelivered.
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")
        self.assertEqual(self.catalog.deliver_calls, [])
        self.assertEqual(self.worker.runs, 0)
        # And the payment watch now sees it through to paid.
        self.catalog.buyer_accept("ord_1")
        self.catalog.confirm_payment("ord_1")
        summary = daemon.run_once()
        self.assertEqual(summary["paid"], 1)
        self.assertEqual(daemon.state.get("ord_1")["status"], "paid")

    def test_crash_expiry_reconcile_still_requested_delivers_recorded(self):
        digest = self._crash_after_checkpoint(server_delivered=False)
        self.advance(61)
        daemon = self.make_daemon(owner="owner-b")
        summary = daemon.run_once()
        self.assertEqual(summary["reclaimed"], 1)
        self.assertEqual(self.catalog.deliver_calls, [("ord_1", digest)])
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")
        self.assertEqual(self.worker.runs, 0)

    def test_reclaim_keeps_worked_with_hash_pending_without(self):
        store = StateStore(Path(self.config.state_path),
                           now_fn=lambda: self.clock[0])
        store.ensure("ord_worked")
        store.acquire_lease("ord_worked", "gone", 60)
        store.transition("ord_worked", "worked", deliverable_sha256="ab" * 32)
        store.ensure("ord_leased")
        store.acquire_lease("ord_leased", "gone", 60)
        self.advance(61)
        self.assertEqual(sorted(store.reclaim_expired()),
                         ["ord_leased", "ord_worked"])
        self.assertEqual(store.get("ord_worked")["status"], "worked")
        self.assertIsNone(store.get("ord_worked")["lease"])
        self.assertEqual(store.get("ord_leased")["status"], "pending")

    def test_failed_deliver_stays_worked_and_reconciles_later(self):
        # Same stranding class: a non-409 deliver failure used to move
        # the order to pending. It must stay worked for reconcile.
        self.catalog.add_order("ord_1")
        self.catalog.deliver_error = FakeCatalogError("bad request", status=400)
        daemon = self.make_daemon()
        daemon.run_once()
        rec = daemon.state.get("ord_1")
        self.assertEqual(rec["status"], "worked")
        self.assertEqual(rec["attempts"], 1)
        summary = daemon.run_once()  # catalog healthy now; reconcile delivers
        self.assertEqual(daemon.state.get("ord_1")["status"], "delivered")
        self.assertEqual(len(self.catalog.deliver_calls), 1)


class TestOrderIdValidation(DaemonTestBase):
    def test_unsafe_order_ids_refused_before_filesystem(self):
        for bad in ("../../etc/passwd", "a/b", "a\\b", "..", "a.b",
                    "ord 1", "ord%2f1", "ord;rm"):
            self.catalog.add_order(bad)
        self.catalog.add_order("ord_good-1_X")
        daemon = self.make_daemon()
        summary = daemon.run_once()
        self.assertEqual(summary["invalid_order_ids"], 8)
        self.assertEqual(summary["delivered"], 1)
        self.assertEqual([c[0] for c in self.catalog.deliver_calls],
                         ["ord_good-1_X"])
        # Nothing was written outside out_dir, and no state records exist
        # for the refused ids.
        written = {p.name for p in self.root.rglob("*.md")}
        self.assertEqual(written, {"ord_good-1_X.md"})
        for bad in ("../../etc/passwd", "a/b", ".."):
            self.assertIsNone(daemon.state.get(bad))


class TestInstanceLockAndOwner(DaemonTestBase):
    def test_second_instance_refuses_to_cycle(self):
        self.catalog.add_order("ord_1")
        first = self.make_daemon(owner="owner-a")
        self.assertEqual(first.run_once()["delivered"], 1)
        second = self.make_daemon(owner="owner-b")
        self.catalog.add_order("ord_2")
        summary = second.run_once()
        self.assertTrue(summary["stopped"])
        self.assertTrue(summary["lock_contended"])
        self.assertEqual(len(self.catalog.deliver_calls), 1)  # no API work
        first.close()  # lock released: the second instance may now cycle
        summary = second.run_once()
        self.assertEqual(summary["delivered"], 1)

    def test_owner_id_stable_across_restarts(self):
        one = ProviderDaemon(self.config,
                             client_factory=lambda: self.catalog,
                             worker=self.worker,
                             now_fn=lambda: self.clock[0],
                             sleep_fn=lambda s: None)
        two = ProviderDaemon(self.config,
                             client_factory=lambda: self.catalog,
                             worker=self.worker,
                             now_fn=lambda: self.clock[0],
                             sleep_fn=lambda s: None)
        self.assertTrue(one.owner_id.startswith("provider-"))
        self.assertEqual(one.owner_id, two.owner_id)

    def test_config_accepts_legacy_max_concurrent_key(self):
        cfg_path = self.root / "cfg.json"
        cfg_path.write_text(json.dumps({"max_concurrent": 3}),
                            encoding="utf-8")
        self.assertEqual(
            ProviderConfig.from_json(str(cfg_path)).max_orders_per_cycle, 3)


def _resolver_returning(*addresses):
    def resolve(host, port, proto=0):
        return [(2, 1, proto, "", (addr, port)) for addr in addresses]
    return resolve


class TestFetchSsrfGuard(unittest.TestCase):
    def test_http_and_credentialed_urls_refused(self):
        for url in ("http://example.org/README.md",
                    "https://user:pass@example.org/README.md",
                    "ftp://example.org/README.md",
                    "https:///README.md"):
            with self.assertRaises(WorkerError, msg=url):
                validate_fetch_url(url)

    def test_non_public_hosts_refused(self):
        for url in ("https://localhost/README.md",
                    "https://foo.local/README.md",
                    "https://127.0.0.1/README.md",
                    "https://10.0.0.5/README.md",
                    "https://192.168.1.1/README.md",
                    "https://172.16.0.1/README.md",
                    "https://169.254.169.254/latest/meta-data/",
                    "https://[::1]/README.md",
                    "https://[fd00::1]/README.md",
                    "https://0.0.0.0/README.md"):
            with self.assertRaises(WorkerError, msg=url):
                validate_fetch_url(url)

    def test_public_https_allowed(self):
        self.assertEqual(
            validate_fetch_url("https://raw.githubusercontent.com/a/b/HEAD/README.md"),
            "https://raw.githubusercontent.com/a/b/HEAD/README.md")
        validate_fetch_url("https://8.8.8.8/README.md")

    def test_hostname_resolving_to_private_refused(self):
        with self.assertRaises(WorkerError):
            validate_fetch_url("https://evil.example/README.md",
                               resolver=_resolver_returning("93.184.216.34",
                                                            "127.0.0.1"))
        validate_fetch_url("https://good.example/README.md",
                           resolver=_resolver_returning("93.184.216.34"))

    def test_worker_refuses_http_note_even_with_fetcher(self):
        worker = DocsLintWorker(fetcher=lambda url: b"# x\n")
        with self.assertRaises(WorkerError):
            worker.run({"id": "o", "note": "http://169.254.169.254/latest/"})
        with self.assertRaises(WorkerError):
            worker.run({"id": "o", "note": "https://127.0.0.1/admin"})

    def test_urllib_fetcher_validates_dns_and_redirect_target(self):
        class ExplodingOpener:
            def open(self, req, timeout=None):
                raise AssertionError("must not connect to a private host")

        fetch = urllib_fetcher(
            resolver=_resolver_returning("10.1.2.3"),
            opener=ExplodingOpener())  # validation raises before connecting
        with self.assertRaises(WorkerError):
            fetch("https://rebind.example/README.md")

        class FakeResponse:
            def geturl(self):
                return "https://127.0.0.1/secret"  # redirect landed inside

            def read(self, n=-1):
                return b"# secret\n"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeOpener:
            def open(self, req, timeout=None):
                return FakeResponse()

        fetch = urllib_fetcher(
            resolver=_resolver_returning("93.184.216.34"),
            opener=FakeOpener())
        with self.assertRaises(WorkerError):
            fetch("https://good.example/README.md")


if __name__ == "__main__":
    unittest.main()
