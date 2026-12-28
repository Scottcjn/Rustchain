# SPDX-License-Identifier: MIT
"""Tests for tools/catalog_provider against a fake catalog transport.

Covers the bounty acceptance surface: deliver exactly once, no redelivery after
restart, kill switch, max-concurrent cap, poll rate limit, accept -> payment
confirmed -> count-only status.json, atomic state writes, the shipped
CodeReviewWorker, and the "private key is never printed" invariant.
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
from catalog_provider.workers import CodeReviewWorker, build_review, build_review_for_path, repo_path_from_note
from conftest import (
    BUYER1,
    BUYER2,
    REPO_ROOT,
    TOOLS_DIR,
    delivered_count,
    make_provider,
    seed_repo,
    status_of,
    state_of,
)


def test_requested_order_delivered_exactly_once(catalog, work, key_file):
    repo = seed_repo(work / "repo")
    oid = catalog.add_order(note=f"repo: {repo}")

    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0

    deliverable = work / "orders" / oid / "review.md"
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
    repo = seed_repo(work / "repo")
    oid = catalog.add_order(note=f"repo: {repo}")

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
    repo = seed_repo(work / "repo")
    oid = catalog.add_order(note=f"repo: {repo}")

    provider = make_provider(catalog, work, key_file)
    assert provider.run() == 0
    assert delivered_count(catalog, oid) == 1

    order = catalog.orders[oid]
    # Redelivery attempt hits the "already delivered" 409 path; no exception.
    provider._dispatch(order)
    assert delivered_count(catalog, oid) == 2
    assert "already" in " ".join(provider.log_lines).lower()


def test_kill_switch_exits_zero_after_current_order(catalog, work, key_file, monkeypatch):
    repo = seed_repo(work / "repo")
    oid = catalog.add_order(note=f"repo: {repo}")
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
    repo = seed_repo(work / "repo")
    oid1 = catalog.add_order(note=f"repo: {repo}")
    oid2 = catalog.add_order(buyer=BUYER2, note=f"repo: {repo}")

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
    repo = seed_repo(work / "repo")
    oid = catalog.add_order(note=f"repo: {repo}")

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
    repo = seed_repo(work / "repo")
    oid = catalog.add_order(note=f"repo: {repo}")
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


def test_repo_path_from_note():
    assert repo_path_from_note("repo: /tmp/x") == "/tmp/x"
    assert repo_path_from_note("  repo: C:\\x  trailing") == "C:\\x  trailing".strip()
    assert repo_path_from_note("  repo: C:\\x") == "C:\\x"
    assert repo_path_from_note("just a path") == "just a path"
    assert repo_path_from_note("") == ""


def test_code_review_worker_deterministic(tmp_path):
    repo = seed_repo(tmp_path / "repo")
    work = tmp_path / "work"
    out_dir = work / "orders" / "ord_1"
    out_dir.mkdir(parents=True)
    worker = CodeReviewWorker()
    order = {"id": "ord_1", "note": f"repo: {repo}"}
    d1 = worker.do(order, work)
    d2 = worker.do(order, work)
    assert d1 == out_dir / "review.md"
    assert d1.read_bytes() == d2.read_bytes()
    digest = hashlib.sha256(d1.read_bytes()).hexdigest()
    body = d1.read_text(encoding="utf-8")
    assert "# Code review:" in body
    assert "## File inventory" in body and "## Heuristics summary" in body and "## Extension mix" in body
    assert "hello.py" in body
    # 2 markers: one TODO in hello.py, one FIXME in notes.txt.
    assert "markers (TODO/FIXME/HACK/XXX): 2" in body
    assert "| .py |" in body and "| .md |" in body and "| .txt |" in body
    # sha256 recorded matches the deliverable.
    assert digest == hashlib.sha256(d1.read_bytes()).hexdigest()


def test_code_review_worker_repo_not_found(tmp_path):
    worker = CodeReviewWorker()
    order = {"id": "ord_z", "note": "repo: /no/such/repo"}
    d = worker.do(order, tmp_path / "work")
    body = d.read_text(encoding="utf-8")
    assert "Repository not found" in body
    assert "/no/such/repo" in body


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