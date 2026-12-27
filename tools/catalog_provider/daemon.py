# SPDX-License-Identifier: MIT
"""Unattended catalog provider daemon: poll, work, deliver, watch payment.

One cycle:

1. **Kill switch.** If the kill-switch file exists, stop before any API
   call. (Also checked between orders.)
2. **Reclaim.** Expired leases are cleared — a crashed worker's order
   with no checkpointed deliverable returns to ``pending`` and is picked
   up again; a ``worked`` order with a recorded sha256 stays ``worked``
   for reconcile (step 3), never stranded in ``pending``.
3. **Reconcile.** Orders left in ``worked`` (deliverable checkpointed,
   ``/deliver`` outcome unknown after a crash or lost response) are
   checked against the catalog: already delivered -> ``delivered``;
   still ``requested`` -> the recorded hash is delivered now. Without
   this step a landed-but-unacknowledged delivery would strand the
   order forever, because the catalog no longer lists it as requested.
4. **Payment watch.** For every order already delivered, ``GET
   /catalog/orders/<id>``: record ``accepted`` when the buyer accepts,
   then poll the payment state until it is ``confirmed``; log the
   confirmation with its ``svc:<order_id>`` memo and tx hash. This is
   the step that turns "delivered" into "paid" — the daemon keeps
   watching across restarts because the watch list lives in state.
5. **Poll.** ``GET /catalog/orders?role=provider&status=requested``
   (rate-limited; 429/5xx backs the whole cycle off exponentially).
6. **Work.** For each new order (up to ``max_orders_per_cycle`` per
   cycle; the daemon is sequential, there are no parallel workers):
   acquire a lease, heartbeat it while the worker runs, write the
   deliverable atomically, record ``worked`` + sha256 in state
   (checkpoint *before* the API call), then ``/deliver``. A crash after
   the checkpoint resumes by delivering the recorded hash — the worker
   is not re-run and a live order is never delivered twice: if the
   server already shows the order delivered, local state reconciles to
   ``delivered``; if the server refuses the hash as a duplicate on
   another live order (409), the order is parked as ``hash_conflict``
   and the daemon moves on instead of crashing.
7. **Status.** Rewrite ``status.json`` atomically: counts only
   (delivered / accepted / paid, distinct buyers), matching the
   catalog's own "work, not volume" standing rule. No RTC totals, no
   prices, anywhere.

Auth is not re-implemented here. Production builds the client exactly
the way ``tools/catalog_cli.py`` does — ``AgentKey.load`` for the Beacon
identity, ``CatalogClient`` over ``urllib_transport`` — loaded from the
sibling ``tools/catalog_cli.py`` via importlib, the same pattern
catalog_cli uses for ``wallet/rustchain_signed_transfer.py``. The daemon
never reads, prints or logs key material; the key lives inside the
client object and nowhere else.

Everything time- or network-shaped is injectable (``client_factory``,
``now_fn``, ``sleep_fn``) so the test suite runs the full lifecycle
against a fake in-memory catalog with no network and no cryptography.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .docs_lint_worker import DocsLintWorker, urllib_fetcher
from .state import InstanceLock, StateStore
from .worker import Worker, WorkerError

log = logging.getLogger("catalog_provider")

# Server-supplied order ids end up in file paths (deliverables/<id>.md)
# and in the deliverable URI template. Anything outside this alphabet
# (path separators, dots, whitespace) is refused before it touches the
# filesystem — stricter than catalog_cli._safe_id, which guards URL path
# segments; this guards local paths.
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

WORKERS: Dict[str, Callable[..., Worker]] = {
    "docs": lambda cfg: DocsLintWorker(
        max_line_length=int(cfg.get("max_line_length", 100)),
        fetcher=urllib_fetcher() if cfg.get("allow_fetch") else None),
}


def load_catalog_cli():
    """tools/catalog_cli.py, loaded the way it loads the transfer builder."""
    path = Path(__file__).resolve().parents[1] / "catalog_cli.py"
    spec = importlib.util.spec_from_file_location("catalog_cli", path)
    if spec is None or spec.loader is None:  # pragma: no cover - broken checkout
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class ProviderConfig:
    category: str = "docs"
    listing_id: str = ""                 # optional: only serve this listing
    state_path: str = "catalog_provider_state.json"
    out_dir: str = "deliverables"
    status_path: str = "status.json"
    kill_switch_path: str = "STOP"
    deliverable_uri_template: str = ""   # e.g. https://example.org/d/{order_id}.md
    poll_interval_s: float = 30.0
    lease_ttl_s: float = 600.0
    # Sequential daemon: this caps orders worked per cycle, it is not a
    # parallel-worker count. (Renamed from max_concurrent, which implied
    # concurrency that never existed; the old key is still accepted.)
    max_orders_per_cycle: int = 2
    max_attempts: int = 5
    min_api_interval_s: float = 1.0      # rate limit between catalog calls
    backoff_base_s: float = 5.0
    backoff_max_s: float = 300.0
    worker_options: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, path: str) -> "ProviderConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if "max_concurrent" in data:  # pre-rename key, same meaning
            data.setdefault("max_orders_per_cycle", data.pop("max_concurrent"))
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        return cls(**data)


class _RateLimiter:
    """Enforces a minimum spacing between catalog API calls."""

    def __init__(self, min_interval_s: float, now_fn, sleep_fn):
        self.min_interval_s = float(min_interval_s)
        self._now = now_fn
        self._sleep = sleep_fn
        self._last = 0.0

    def wait(self) -> None:
        now = self._now()
        delay = self._last + self.min_interval_s - now
        if delay > 0:
            self._sleep(delay)
            now = self._now()
        self._last = now


class ProviderDaemon:
    """Poll -> work -> deliver -> payment-watch, restart-safe throughout."""

    def __init__(self, config: ProviderConfig, client_factory: Callable[[], Any],
                 worker: Worker, now_fn: Callable[[], float] = time.time,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 owner_id: Optional[str] = None):
        self.config = config
        self._client_factory = client_factory
        self._client: Any = None
        self.worker = worker
        self._now = now_fn
        self._sleep = sleep_fn
        self.state = StateStore(Path(config.state_path), now_fn=now_fn)
        # Stable across restarts: persisted in the state file (an
        # explicit owner_id still wins, e.g. in tests).
        self.owner_id = owner_id or self.state.owner_id()
        self._lock = InstanceLock(Path(config.state_path))
        self._lock_held = False
        self._limiter = _RateLimiter(config.min_api_interval_s, now_fn, sleep_fn)
        self._backoff_until = 0.0
        self._backoff_s = config.backoff_base_s
        self._stopped = False

    def close(self) -> None:
        """Release the single-instance lock (process exit also releases)."""
        self._lock.release()
        self._lock_held = False

    def _ensure_instance_lock(self) -> bool:
        """Take the single-instance lock on first cycle; hold it for life."""
        if self._lock_held:
            return True
        if not self._lock.supported:
            log.warning("fcntl unavailable: single-instance lock is a "
                        "no-op on this platform; run one daemon per "
                        "state file")
            self._lock_held = True
            return True
        if self._lock.acquire():
            self._lock_held = True
            return True
        return False

    # -- plumbing --------------------------------------------------------

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        self._limiter.wait()
        return fn(*args)

    def _kill_switch_on(self) -> bool:
        return Path(self.config.kill_switch_path).exists()

    @staticmethod
    def _status_of(exc: BaseException) -> Optional[int]:
        status = getattr(exc, "status", None)
        return int(status) if isinstance(status, int) else None

    def _back_off(self, exc: BaseException) -> None:
        self._backoff_until = self._now() + self._backoff_s
        log.warning("catalog call failed (%s); backing off %.0fs",
                    exc, self._backoff_s)
        self._backoff_s = min(self._backoff_s * 2, self.config.backoff_max_s)

    def _atomic_write(self, path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    # -- status.json -----------------------------------------------------

    def write_status(self) -> Dict[str, Any]:
        counts = self.state.counts()
        status = {
            "provider": self.owner_id,
            "category": self.config.category,
            "updated_at": self._now(),
            **counts,
        }
        self._atomic_write(Path(self.config.status_path),
                           json.dumps(status, indent=2, sort_keys=True).encode())
        return status

    # -- payment watch ---------------------------------------------------

    def _watch_payments(self, summary: Dict[str, Any]) -> None:
        for order_id, rec in list(self.state.orders.items()):
            if rec["status"] not in ("delivered", "accepted"):
                continue
            try:
                order = self._call(self.client.get_order, order_id)
            except Exception as exc:
                if self._status_of(exc) in (429,) or (self._status_of(exc) or 0) >= 500:
                    self._back_off(exc)
                    # Surface the failure in the cycle summary: a backed-off
                    # watch must never look identical to a clean one.
                    summary["backing_off"] = True
                    summary["payment_watch_error"] = f"{type(exc).__name__}: {exc}"
                    break
                log.warning("payment watch %s: %s", order_id, exc)
                summary["payment_watch_errors"] += 1
                continue
            server_status = order.get("status")
            raw_payment = order.get("payment")
            payment = raw_payment if isinstance(raw_payment, dict) else {}
            if server_status == "accepted" and not isinstance(raw_payment, dict):
                # Accepted with no payment object is an anomaly, not a
                # silent "unpaid": count it so the cycle summary shows it.
                log.warning("order %s accepted but payment object missing/"
                            "malformed; treating as unpaid", order_id)
                summary["payment_missing"] += 1
            if server_status == "rejected":
                self.state.transition(order_id, "rejected", "buyer rejected")
                summary["rejected"] += 1
            elif server_status == "cancelled":
                self.state.transition(order_id, "cancelled", "cancelled on catalog")
                summary["cancelled"] += 1
            elif server_status == "accepted":
                pay_state = payment.get("state")
                if pay_state == "confirmed":
                    self.state.transition(
                        order_id, "paid",
                        f"payment confirmed tx={payment.get('tx_hash')}",
                        payment={"state": "confirmed",
                                 "tx_hash": payment.get("tx_hash"),
                                 "memo": f"svc:{order_id}",
                                 "confirmed_at": self._now()})
                    log.info("order %s PAID (memo svc:%s tx %s)",
                             order_id, order_id, payment.get("tx_hash"))
                    summary["paid"] += 1
                elif rec["status"] != "accepted" or \
                        rec["payment"].get("state") != pay_state:
                    self.state.transition(
                        order_id, "accepted", f"payment {pay_state}",
                        payment={"state": pay_state,
                                 "tx_hash": payment.get("tx_hash"),
                                 "memo": f"svc:{order_id}",
                                 "confirmed_at": None})
                    summary["accepted"] += 1

    # -- reconcile ---------------------------------------------------------

    def _reconcile_worked(self, summary: Dict[str, Any]) -> None:
        """Resolve orders stuck in ``worked`` (deliver outcome unknown).

        A ``worked`` order has a checkpointed deliverable whose ``/deliver``
        call may or may not have landed (lost response, crash, 5xx). The
        catalog no longer lists it as ``requested`` if the call landed, so
        the requested-poll will never see it again — reconcile explicitly:
        server ``delivered``/``accepted`` -> local ``delivered`` (payment
        watch takes it from there); server still ``requested`` -> deliver
        the recorded hash now; ``rejected``/``cancelled`` -> terminal.
        """
        for order_id, rec in list(self.state.orders.items()):
            if rec["status"] != "worked":
                continue
            if self._kill_switch_on():
                summary["stopped"] = True
                self._stopped = True
                return
            if not self.state.acquire_lease(order_id, self.owner_id,
                                            self.config.lease_ttl_s):
                continue
            try:
                try:
                    order = self._call(self.client.get_order, order_id)
                except Exception as exc:
                    if self._status_of(exc) == 429 or (self._status_of(exc) or 0) >= 500:
                        self._back_off(exc)
                        return
                    log.warning("reconcile %s: %s", order_id, exc)
                    continue
                server_status = order.get("status")
                if server_status in ("delivered", "accepted"):
                    self.state.transition(
                        order_id, "delivered",
                        "reconciled: catalog already shows delivered")
                    summary["delivered"] += 1
                elif server_status == "rejected":
                    self.state.transition(order_id, "rejected", "buyer rejected")
                    summary["rejected"] += 1
                elif server_status == "cancelled":
                    self.state.transition(order_id, "cancelled",
                                          "cancelled on catalog")
                    summary["cancelled"] += 1
                elif server_status == "requested":
                    self._deliver_recorded(order_id, summary)
            finally:
                self.state.release_lease(order_id, self.owner_id)

    # -- work ------------------------------------------------------------

    def _wanted(self, order: Dict[str, Any]) -> bool:
        if self.config.listing_id and order.get("listing_id") != self.config.listing_id:
            return False
        category = order.get("category")
        if category and category != self.config.category:
            return False
        return True

    def _deliver_recorded(self, order_id: str, summary: Dict[str, Any]) -> None:
        """Deliver the hash already checkpointed in state (idempotent)."""
        rec = self.state.get(order_id)
        digest = rec["deliverable_sha256"]
        uri = None
        if self.config.deliverable_uri_template:
            uri = self.config.deliverable_uri_template.format(order_id=order_id)
        try:
            self._call(self.client.deliver, order_id, digest, uri)
        except Exception as exc:
            status = self._status_of(exc)
            if status == 429 or (status or 0) >= 500:
                self._back_off(exc)
                return
            # Reconcile against the catalog before deciding what happened:
            # a 4xx here often means "already delivered" (our earlier call
            # landed but the response was lost) — that is success, not an
            # error. A hash refused as a duplicate on another live order
            # parks the order; it must never crash the daemon.
            try:
                order = self._call(self.client.get_order, order_id)
            except Exception:
                order = {}
            if order.get("status") in ("delivered", "accepted"):
                self.state.transition(order_id, "delivered",
                                      "reconciled: catalog already shows delivered")
                summary["delivered"] += 1
            elif status == 409 or "hash" in str(exc).lower() \
                    or "duplicate" in str(exc).lower():
                self.state.transition(
                    order_id, "hash_conflict",
                    "catalog refused deliverable hash as duplicate on a live order")
                log.warning("order %s: deliverable hash conflict; parked", order_id)
                summary["hash_conflicts"] += 1
            else:
                attempts = rec.get("attempts", 0) + 1
                if attempts >= self.config.max_attempts:
                    self.state.transition(order_id, "failed",
                                          f"deliver failed {attempts}x: {exc}",
                                          attempts=attempts)
                    summary["failed"] += 1
                else:
                    # Stay "worked": the deliverable hash is checkpointed
                    # and the /deliver outcome may still be unknown, so
                    # reconcile (which scans worked) must keep seeing
                    # this order. "pending" would strand it the same way
                    # the old lease reclaim did.
                    self.state.transition(order_id, "worked",
                                          f"deliver attempt {attempts} failed: {exc}",
                                          attempts=attempts)
            return
        self.state.transition(order_id, "delivered", f"sha256 {digest}")
        log.info("order %s delivered sha256=%s", order_id, digest)
        summary["delivered"] += 1

    def _work_order(self, order: Dict[str, Any], summary: Dict[str, Any]) -> None:
        order_id = str(order["id"])
        if not ORDER_ID_RE.match(order_id):
            # Never let a server-supplied id reach a file path unchecked.
            log.warning("refusing order with unsafe id %r", order_id)
            summary["invalid_order_ids"] += 1
            return
        rec = self.state.ensure(order_id, buyer=str(order.get("buyer") or ""),
                                listing_id=str(order.get("listing_id") or ""))
        if rec["status"] in ("delivered", "accepted", "paid", "rejected",
                             "cancelled", "failed", "hash_conflict"):
            return  # already handled; a restart must never redeliver
        if not self.state.acquire_lease(order_id, self.owner_id,
                                        self.config.lease_ttl_s):
            return  # another live owner holds it
        try:
            if rec["status"] == "worked" and rec.get("deliverable_sha256"):
                # Crash recovery: deliverable + hash were checkpointed
                # before a previous crash. Deliver the recorded hash;
                # do not re-run the worker.
                self._deliver_recorded(order_id, summary)
                return
            self.state.heartbeat(order_id, self.owner_id, self.config.lease_ttl_s)
            try:
                deliverable = self.worker.run(order)
            except WorkerError as exc:
                self.state.transition(order_id, "failed", f"worker: {exc}")
                log.warning("order %s: worker cannot fulfil: %s", order_id, exc)
                summary["failed"] += 1
                return
            self.state.heartbeat(order_id, self.owner_id, self.config.lease_ttl_s)
            out_path = Path(self.config.out_dir) / f"{order_id}.md"
            self._atomic_write(out_path, deliverable)
            digest = hashlib.sha256(deliverable).hexdigest()
            # Checkpoint BEFORE the API call: from here on, any restart
            # delivers exactly this hash for this order.
            self.state.transition(order_id, "worked", f"sha256 {digest}",
                                  deliverable_sha256=digest,
                                  deliverable_path=str(out_path))
            self._deliver_recorded(order_id, summary)
        finally:
            self.state.release_lease(order_id, self.owner_id)

    # -- cycle -----------------------------------------------------------

    def run_once(self) -> Dict[str, Any]:
        """One poll/work/watch cycle. Returns a summary dict."""
        summary: Dict[str, Any] = {"stopped": False, "backing_off": False,
                                   "delivered": 0, "accepted": 0, "paid": 0,
                                   "rejected": 0, "cancelled": 0, "failed": 0,
                                   "hash_conflicts": 0, "reclaimed": 0,
                                   "payment_watch_errors": 0,
                                   "payment_missing": 0,
                                   "invalid_order_ids": 0,
                                   "lock_contended": False,
                                   "payment_watch_error": None}
        if not self._ensure_instance_lock():
            # Another live daemon owns this state file. Cycling anyway
            # would race its state writes; refuse before any API call.
            log.warning("another catalog_provider instance holds the lock "
                        "for %s; not cycling", self.config.state_path)
            summary["stopped"] = True
            summary["lock_contended"] = True
            return summary
        if self._kill_switch_on():
            log.warning("kill switch %s present; stopping before any API call",
                        self.config.kill_switch_path)
            summary["stopped"] = True
            self._stopped = True
            self.write_status()
            return summary
        if self._now() < self._backoff_until:
            summary["backing_off"] = True
            return summary

        reclaimed = self.state.reclaim_expired()
        summary["reclaimed"] = len(reclaimed)
        for order_id in reclaimed:
            log.info("order %s: expired lease reclaimed", order_id)

        self._reconcile_worked(summary)
        if summary["stopped"]:
            self.write_status()
            return summary
        self._watch_payments(summary)
        if self._now() < self._backoff_until:
            summary["backing_off"] = True
            self.write_status()
            return summary

        try:
            data = self._call(self.client.my_orders, "provider", "requested")
        except Exception as exc:
            self._back_off(exc)
            summary["backing_off"] = True
            self.write_status()
            return summary
        self._backoff_s = self.config.backoff_base_s  # healthy again

        orders = data.get("orders") if isinstance(data, dict) else data
        if not isinstance(orders, list):
            log.warning("unexpected /catalog/orders response shape; skipping cycle")
            self.write_status()
            return summary

        worked_this_cycle = 0
        for order in orders:
            if self._kill_switch_on():
                summary["stopped"] = True
                self._stopped = True
                break
            if worked_this_cycle >= self.config.max_orders_per_cycle:
                log.info("max_orders_per_cycle=%d reached; deferring "
                         "remaining orders to the next cycle",
                         self.config.max_orders_per_cycle)
                break
            if not isinstance(order, dict) or not order.get("id"):
                continue
            if not self._wanted(order):
                continue
            if not ORDER_ID_RE.match(str(order["id"])):
                # Refused before any file path; does not consume a
                # per-cycle work slot. _work_order re-checks as defense.
                log.warning("refusing order with unsafe id %r", order["id"])
                summary["invalid_order_ids"] += 1
                continue
            worked_this_cycle += 1
            self._work_order(order, summary)

        self.write_status()
        return summary

    def run_forever(self, max_cycles: Optional[int] = None) -> int:
        cycles = 0
        while not self._stopped:
            summary = self.run_once()
            cycles += 1
            if summary["stopped"] or (max_cycles and cycles >= max_cycles):
                break
            self._sleep(self.config.poll_interval_s)
        return cycles


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_production_client(node: str, insecure: bool,
                            identity: Optional[str]) -> Any:
    """The catalog client, built exactly the way catalog_cli.py builds it."""
    cli = load_catalog_cli()
    agent = cli.AgentKey.load(identity)  # never printed or logged
    transport = cli.urllib_transport(node, insecure=insecure)
    return cli.CatalogClient(transport, agent)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="catalog_provider",
        description="Unattended RustChain catalog provider daemon.")
    parser.add_argument("--config", required=True, help="provider config JSON")
    parser.add_argument("--node", default=os.environ.get("RUSTCHAIN_NODE",
                                                         "https://rustchain.org"))
    parser.add_argument("--insecure", action="store_true",
                        help="skip TLS verification (self-signed node IPs only)")
    parser.add_argument("--identity", help="Beacon agent key file "
                        "(default $BEACON_IDENTITY_PATH or ~/.beacon/identity/agent.key)")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--status", action="store_true",
                        help="print status.json counts and exit (no API calls)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    config = ProviderConfig.from_json(args.config)
    if config.category not in WORKERS:
        print(f"error: no worker shipped for category {config.category!r} "
              f"(have: {', '.join(sorted(WORKERS))})", file=sys.stderr)
        return 2
    worker = WORKERS[config.category](config.worker_options)

    if args.status:
        store = StateStore(Path(config.state_path))
        print(json.dumps(store.counts(), indent=2, sort_keys=True))
        return 0

    daemon = ProviderDaemon(
        config,
        client_factory=lambda: build_production_client(
            args.node, args.insecure, args.identity),
        worker=worker)
    log.info("catalog provider %s serving category %s (kill switch: %s)",
             daemon.owner_id, config.category, config.kill_switch_path)
    if args.once:
        summary = daemon.run_once()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    daemon.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
