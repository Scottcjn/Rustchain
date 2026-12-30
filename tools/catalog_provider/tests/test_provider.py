# SPDX-License-Identifier: MIT
"""Tests for tools/catalog_provider against a fake catalog transport.

Covers the bounty acceptance surface: deliver exactly once, no redelivery after
restart, kill switch, max-concurrent cap, poll rate limit, accept -> payment
confirmed -> count-only status.json, atomic state writes, refusing orders the
worker will not serve, and the "private key is never printed" invariant.
The shipped worker has its own file, test_docs_lint_worker.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from catalog_provider.provider import CatalogProvider
from conftest import (
    BUYER1,
    BUYER2,
    REPO_ROOT,
    TOOLS_DIR,
    delivered_count,
    COMMIT,
    FakeFetcher,
    REPO_URL,
    make_provider,
    status_of,
    state_of,
)


def test_requested_order_delivered_exactly_once(catalog, work, key_file):
    oid = catalog.add_order()

    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0

    deliverable = work / "orders" / oid / "docs-lint.md"
    assert deliverable.exists()
    digest = hashlib.sha256(deliverable.read_bytes()).hexdigest()
    st = state_of(work)
    assert st["orders"][oid]["sha256"] == digest
    assert st["orders"][oid]["deliverable_path"] == str(deliverable)
    assert st["orders"][oid]["delivered_at"]
    assert delivered_count(catalog, oid) == 1
    status = status_of(work)
    assert status["orders_delivered"] == 1 and status["distinct_buyers"] == 1


def test_restart_does_not_redeliver_live_order(catalog, work, key_file):
    oid = catalog.add_order()

    first = make_provider(catalog, work, key_file)
    assert first.run() == 0
    assert delivered_count(catalog, oid) == 1

    # New daemon instance, same state file: the order must not be redelivered.
    second = make_provider(catalog, work, key_file)
    assert second.run() == 0
    assert delivered_count(catalog, oid) == 1
    # The second poll still happened; the dispatch was skipped because state
    # already recorded delivered_at for this live order.
    restart_log = [e for e in catalog.request_log if e[0] == "GET" and "role=provider" in e[1]]
    assert len(restart_log) == 2
    delivered_posts = [e for e in catalog.request_log if e[0] == "POST" and e[1].endswith("/deliver")]
    assert len(delivered_posts) == 1


def test_already_delivered_server_reply_is_success(catalog, work, key_file):
    """The server's "already delivered" 409 must be treated as success."""
    oid = catalog.add_order()

    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    assert delivered_count(catalog, oid) == 1

    order = catalog.orders[oid]
    # Redelivery attempt hits the "already delivered" 409 path; no exception.
    provider._dispatch(order)
    assert delivered_count(catalog, oid) == 2
    assert "already" in " ".join(provider.log_lines).lower()


def test_kill_switch_exits_zero_after_current_order(catalog, work, key_file, monkeypatch):
    oid = catalog.add_order()
    kill_path = work / "kill"

    clock = {"t": 100.0}
    provider = make_provider(catalog, work, key_file, kill_switch=kill_path, once=False)
    provider._clock = lambda: clock["t"]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        kill_path.write_text("stop")

    provider._sleeper = fake_sleep

    assert provider.run() == 0
    assert kill_path.exists()
    assert delivered_count(catalog, oid) == 1
    # The loop stopped right after the current order: only one poll, one deliver.
    assert len([e for e in catalog.request_log if e[0] == "GET" and "role=provider" in e[1]]) == 1
    assert "kill switch file present" in " ".join(provider.log_lines)


def test_max_concurrent_cap_orders_dispatched_after_completion(catalog, work, key_file):
    oid1 = catalog.add_order()
    oid2 = catalog.add_order(buyer=BUYER2)

    provider = make_provider(catalog, work, key_file, max_concurrent=1)
    assert provider.run() == 0
    assert delivered_count(catalog, oid1) == 1 and delivered_count(catalog, oid2) == 1
    assert provider.max_inflight_seen <= 1
    joined = " ".join(provider.log_lines)
    i_dispatch_1 = joined.find(f"dispatch order {oid1}")
    i_done_1 = joined.find(f"delivered order {oid1}")
    i_dispatch_2 = joined.find(f"dispatch order {oid2}")
    assert 0 < i_dispatch_1 < i_done_1 < i_dispatch_2


def test_rate_limit_honors_min_interval(catalog, work, key_file, monkeypatch):
    provider = make_provider(catalog, work, key_file, once=False)
    clock = [100.0]
    provider._clock = lambda: clock[0]
    slept = []
    monkeypatch.setattr(provider, "_sleeper", lambda s: slept.append(s))

    # First poll "happened" at t=100.
    provider._last_poll = 100.0
    # Next poll is only 5s later; interval is 30s -> daemon must sleep ~25s.
    clock[0] = 105.0
    provider._wait_for_next_poll()
    assert len(slept) == 1 and abs(slept[0] - 25.0) < 1e-6
    assert provider._last_poll == 105.0

    # Two polls closer than the interval still honour the interval.
    slept.clear()
    clock[0] = 106.0  # 1s after the previous poll
    provider._wait_for_next_poll()
    assert len(slept) == 1 and abs(slept[0] - 29.0) < 1e-6


def test_accept_then_payment_confirmed_writes_count_only_status(catalog, work, key_file):
    oid = catalog.add_order()

    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    assert status_of(work)["orders_delivered"] == 1

    catalog.accept(oid)
    provider._watch_payments()
    status = status_of(work)
    assert status["orders_delivered"] == 1 and status["orders_accepted"] == 1 and status["orders_paid"] == 0

    catalog.confirm_payment(oid)
    provider._watch_payments()
    status = status_of(work)
    assert status == {"orders_delivered": 1, "orders_accepted": 1, "orders_paid": 1, "distinct_buyers": 1}
    text = json.dumps(status)
    assert "rtc" not in text.lower()
    assert "total" not in text.lower()
    assert "amount" not in text.lower()
    assert "payment confirmed for order" in " ".join(provider.log_lines)
    assert state_of(work)["orders"][oid]["paid_at"]


def test_closed_orders_stop_being_watched(catalog, work, key_file):
    oid = catalog.add_order()
    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    catalog.reject(oid)
    provider._watch_payments()
    st = state_of(work)
    assert st["orders"][oid].get("closed_at")
    before = len(catalog.request_log)
    provider._watch_payments()  # second pass skips closed order -> no extra GET
    assert len(catalog.request_log) == before


def test_state_written_atomically(tmp_path, key_file, monkeypatch):
    work = tmp_path / "work"
    provider = CatalogProvider(identity=key_file[0], work_dir=work, once=True, transport=lambda m, p, b, h: (200, {"orders": []}))
    replaced = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replaced.append((str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    provider._save_state()
    assert any(dst == str(work / "state.json") for _, dst in replaced)
    assert list(work.glob("state.json.*.tmp")) == []
    data = json.loads((work / "state.json").read_text(encoding="utf-8"))
    assert data == {"orders": {}}

    provider._state["orders"]["ord_x"] = {"sha256": "abc"}
    provider._save_state()
    assert json.loads((work / "state.json").read_text(encoding="utf-8"))["orders"]["ord_x"]["sha256"] == "abc"
    assert list(work.glob("state.json.*.tmp")) == []
    assert len(replaced) >= 2
    for src, dst in replaced:
        assert Path(src).parent == work
        assert Path(dst) == work / "state.json"


def test_corrupt_state_is_recovered_gracefully(tmp_path, key_file):
    work = tmp_path / "work"
    work.mkdir()
    (work / "state.json").write_text("{not valid json", encoding="utf-8")
    provider = CatalogProvider(identity=key_file[0], work_dir=work, once=True, transport=lambda m, p, b, h: (200, {"orders": []}))
    provider.run()  # must not raise on the corrupt file
    assert json.loads((work / "state.json").read_text(encoding="utf-8"))["orders"] == {}


def test_private_key_never_printed_or_logged(catalog, work, key_file, capsys):
    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    out, err = capsys.readouterr()
    combined = out + err + " ".join(provider.log_lines) + (work / "provider.log").read_text(encoding="utf-8", errors="replace")
    assert key_file[1] not in combined
    assert key_file[1].lower() not in combined
    assert "private_key" not in combined
    # Public agent id is fine to log.
    assert key_file[2] in out or key_file[2] in " ".join(provider.log_lines)


def test_local_path_note_is_refused_and_cancelled_without_fetching(catalog, work, key_file):
    """A buyer must not be able to point the worker at the provider's disk."""
    fetcher = FakeFetcher()
    oid = catalog.add_order(note="repo: /etc/ssh")

    provider = make_provider(catalog, work, key_file, fetcher=fetcher)
    assert provider.run() == 0

    assert fetcher.calls == []
    assert delivered_count(catalog, oid) == 0
    assert not (work / "orders" / oid / "docs-lint.md").exists()
    assert catalog.orders[oid]["status"] == "cancelled"
    assert "provider refused" in catalog.orders[oid]["close_reason"]
    rec = state_of(work)["orders"][oid]
    assert rec["closed_at"] and "commit" in rec["refused_reason"]
    assert status_of(work)["orders_delivered"] == 0


def test_refused_order_is_not_retried_after_restart(catalog, work, key_file):
    fetcher = FakeFetcher()
    oid = catalog.add_order(note=f"repo: file:///etc\ncommit: {COMMIT}")
    assert make_provider(catalog, work, key_file, fetcher=fetcher).run() == 0
    assert catalog.orders[oid]["status"] == "cancelled"
    # Pretend the node still lists it: the saved state alone must stop a retry.
    catalog.orders[oid]["status"] = "requested"
    before = len(catalog.request_log)
    assert make_provider(catalog, work, key_file, fetcher=fetcher).run() == 0
    assert fetcher.calls == []
    assert [e for e in catalog.request_log[before:] if e[0] == "POST"] == []


def test_two_orders_for_same_commit_get_different_hashes(catalog, work, key_file):
    """The node lets one deliverable hash settle one order, so reports differ per order."""
    oid1 = catalog.add_order()
    oid2 = catalog.add_order(buyer=BUYER2)
    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    h1 = catalog.orders[oid1]["deliverable_hash"]
    h2 = catalog.orders[oid2]["deliverable_hash"]
    assert h1 and h2 and h1 != h2
    assert catalog.orders[oid1]["status"] == catalog.orders[oid2]["status"] == "delivered"


def test_fetch_failure_is_retried_then_cancelled(catalog, work, key_file):
    fetcher = FakeFetcher(error=RuntimeError("git fetch failed: could not resolve host"))
    oid = catalog.add_order()

    for attempt in (1, 2):
        provider = make_provider(catalog, work, key_file, fetcher=fetcher, max_attempts=3)
        assert provider.run() == 0
        assert catalog.orders[oid]["status"] == "requested"
        assert state_of(work)["orders"][oid]["attempts"] == attempt

    provider = make_provider(catalog, work, key_file, fetcher=fetcher, max_attempts=3)
    assert provider.run() == 0
    assert len(fetcher.calls) == 3
    assert catalog.orders[oid]["status"] == "cancelled"
    assert "after 3 attempts" in catalog.orders[oid]["close_reason"]
    assert delivered_count(catalog, oid) == 0
    # No fetch scratch directory is left behind.
    assert not (work / "orders" / oid / "fetch").exists()


def test_deliverable_uri_sent_only_when_operator_sets_base_url(catalog, work, key_file):
    oid = catalog.add_order()
    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    post = [e for e in catalog.request_log if e[0] == "POST" and e[1].endswith("/deliver")][0]
    assert set(post[2]) == {"deliverable_hash"}

    oid2 = catalog.add_order(buyer=BUYER2)
    provider = make_provider(
        catalog, work, key_file, deliverable_base_url="https://files.example.test/reports/"
    )
    assert provider.run() == 0
    assert catalog.orders[oid2]["deliverable_uri"] == f"https://files.example.test/reports/{oid2}/docs-lint.md"
    assert catalog.orders[oid]["deliverable_uri"] is None


def test_deliverable_base_url_must_be_https(catalog, work, key_file):
    with pytest.raises(ValueError):
        make_provider(catalog, work, key_file, deliverable_base_url="http://files.example.test")


def test_fetcher_receives_validated_request(catalog, work, key_file):
    fetcher = FakeFetcher()
    oid = catalog.add_order()
    provider = make_provider(catalog, work, key_file, fetcher=fetcher)
    assert provider.run() == 0
    (request, scratch), = fetcher.calls
    assert request.url == REPO_URL and request.commit == COMMIT
    assert scratch == work / "orders" / oid / "fetch"
    assert not scratch.exists()


def test_cli_help_and_once(monkeypatch):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(TOOLS_DIR)
    monkeypatch.delenv("RUSTCHAIN_NODE", raising=False)
    result = subprocess.run(
        [sys.executable, "-m", "catalog_provider", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "catalog_provider" in result.stdout
    assert "--once" in result.stdout
    assert "--poll-interval" in result.stdout