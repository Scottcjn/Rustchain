# SPDX-License-Identifier: MIT
"""The catalog provider daemon.

Watches ``GET /catalog/orders?role=provider&status=requested`` for a configured
listing, dispatches each requested order to a pluggable :class:`Worker`, posts
the deliverable sha256 to ``POST /catalog/orders/<id>/deliver`` through the
shared :class:`catalog_cli.CatalogClient` (auth is not re-implemented), records
per-order state on disk (a restart never re-delivers a live order), and watches
accepted orders until the buyer's payment reads ``confirmed``.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

from catalog_cli import AgentKey, CatalogClient, CatalogError, sha256_file  # noqa: E402

from .workers import DocsLintWorker, OrderRejected, Worker

CATEGORIES = ("review", "docs", "testing")
DEFAULT_POLL_INTERVAL = 30.0
DEFAULT_MAX_CONCURRENT = 3
DEFAULT_WORK_DIR = Path("catalog_provider_work")
DEFAULT_MAX_ATTEMPTS = 3


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CatalogProvider:
    """Unattended provider daemon for one catalog listing."""

    def __init__(
        self,
        node: Optional[str] = None,
        identity: Optional[str] = None,
        listing_key: Optional[str] = None,
        category: str = "docs",
        work_dir: Path = DEFAULT_WORK_DIR,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        kill_switch: Optional[Path] = None,
        transport: Optional[Callable[[str, str, bytes, Dict[str, str]], Any]] = None,
        once: bool = False,
        worker_factory: Optional[Callable[[str], Worker]] = None,
        log_stream: Any = None,
        deliverable_base_url: Optional[str] = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        if category not in CATEGORIES:
            raise ValueError(f"--category must be one of: {', '.join(CATEGORIES)}")
        if poll_interval <= 0:
            raise ValueError("--poll-interval must be positive")
        if max_concurrent < 1:
            raise ValueError("--max-concurrent must be at least 1")
        if deliverable_base_url is not None:
            deliverable_base_url = str(deliverable_base_url).strip().rstrip("/")
            if not deliverable_base_url.startswith("https://"):
                raise ValueError("--deliverable-base-url must be an https URL")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.node = node or os.environ.get("RUSTCHAIN_NODE") or "https://rustchain.org"
        self.identity_arg = identity
        self.listing_key = listing_key
        self.category = category
        self.work_dir = Path(work_dir)
        self.poll_interval = float(poll_interval)
        self.max_concurrent = int(max_concurrent)
        self.kill_switch = Path(kill_switch) if kill_switch else None
        self._transport = transport
        self.once = once
        self.worker_factory = worker_factory or (lambda cat: DocsLintWorker())
        self.deliverable_base_url = deliverable_base_url
        self.max_attempts = int(max_attempts)
        self.log_stream = log_stream or sys.stdout
        self.log_lines: list = []
        self.state_file = self.work_dir / "state.json"
        self.status_file = self.work_dir / "status.json"
        self.log_file = self.work_dir / "provider.log"
        self.agent: Optional[AgentKey] = None
        self.client: Optional[CatalogClient] = None
        self._state: Dict[str, Any] = {"orders": {}}
        self._inflight: Set[str] = set()
        self.max_inflight_seen = 0
        # Clock hooks: tests monkeypatch these instead of sleeping real time.
        self._clock = time.monotonic
        self._sleeper = time.sleep
        self._last_poll = self._clock()

    # -- identity: loaded exactly like tools/catalog_cli.py ----------------

    def _load_identity(self) -> AgentKey:
        """Load the Beacon identity exactly as ``catalog_cli`` does.

        Resolution order matches ``AgentKey.load``: ``--identity``,
        ``$BEACON_IDENTITY_PATH``, ``~/.beacon/identity/agent.key``. Encrypted
        keystores read ``$BEACON_IDENTITY_PASSWORD`` or a prompt (never logged).
        """
        path = self.identity_arg
        if path is None:
            path = os.environ.get("BEACON_IDENTITY_PATH")
        return AgentKey.load(path)

    # -- state / status ----------------------------------------------------

    def _load_state(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        if not self.state_file.exists():
            self._save_state()
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._log("state file unreadable; starting with fresh state")
            self._state = {"orders": {}}
            self._save_state()
            return
        if isinstance(data, dict) and isinstance(data.get("orders"), dict):
            self._state = data
        else:
            self._state = {"orders": {}}
            self._save_state()

    def _save_state(self) -> None:
        """Write state.json atomically (temp file in the same dir + rename)."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.work_dir / f"state.json.{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(str(tmp), str(self.state_file))

    def _write_status(self) -> None:
        """status.json: counts only (no RTC totals, matching the catalog rule)."""
        orders = self._state.get("orders", {}).values()
        status = {
            "orders_delivered": sum(1 for r in orders if r.get("delivered_at")),
            "orders_accepted": sum(1 for r in orders if r.get("accepted_at")),
            "orders_paid": sum(1 for r in orders if r.get("paid_at")),
            "distinct_buyers": len({r.get("buyer") for r in orders if r.get("buyer")}),
        }
        self.work_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.work_dir / f"status.json.{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(str(tmp), str(self.status_file))

    # -- logging -----------------------------------------------------------

    def _log(self, msg: str) -> None:
        line = f"[{_iso_now()}] {msg}"
        self.log_lines.append(line)
        try:
            print(line, file=self.log_stream)
        except OSError:
            pass
        try:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            with open(self.log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    # -- loop --------------------------------------------------------------

    def run(self) -> int:
        """Run the daemon loop. Returns the process exit code (0 on a clean stop)."""
        try:
            self.agent = self._load_identity()
        except CatalogError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except (OSError, ValueError) as exc:
            print(f"error: cannot load identity: {exc}", file=sys.stderr)
            return 1
        from catalog_cli import urllib_transport

        transport = self._transport or urllib_transport(self.node)
        self.client = CatalogClient(transport, self.agent)
        self._load_state()
        self._log(
            f"provider {self.agent.agent_id} started: node={self.node} "
            f"poll_interval={self.poll_interval:g}s max_concurrent={self.max_concurrent} "
            f"once={self.once}"
        )
        while True:
            if self.kill_switch is not None and self.kill_switch.exists():
                self._log("kill switch file present; exiting 0")
                self._write_status()
                return 0
            self._last_poll = self._clock()
            try:
                self._poll_and_dispatch()
            except CatalogError as exc:
                self._log(f"poll/dispatch catalog error: {exc}")
            except OSError as exc:
                self._log(f"poll/dispatch io error: {exc}")
            if self.once:
                self._write_status()
                return 0
            self._wait_for_next_poll()

    def _poll_and_dispatch(self) -> None:
        data = self.client.my_orders(role="provider", status="requested")
        orders = data.get("orders") if isinstance(data, dict) else []
        if not isinstance(orders, list):
            orders = []
        self._watch_payments()
        for order in orders:
            oid = str(order.get("id", ""))
            if not oid:
                continue
            listing_id = order.get("listing_id")
            if self.listing_key and listing_id != self.listing_key:
                continue
            rec = self._state.setdefault("orders", {}).get(oid, {})
            if rec.get("delivered_at") or rec.get("closed_at"):
                continue
            if oid in self._inflight:
                continue
            if len(self._inflight) >= self.max_concurrent:
                self._log(f"max-concurrent {self.max_concurrent} reached; deferring {oid}")
                continue
            self.max_inflight_seen = max(self.max_inflight_seen, len(self._inflight) + 1)
            self._dispatch(order)

    def _dispatch(self, order: Dict[str, Any]) -> None:
        oid = str(order["id"])
        self._inflight.add(oid)
        try:
            self._log(f"dispatch order {oid}")
            worker = self.worker_factory(order.get("category", self.category))
            deliverable = worker.do(order, self.work_dir)
        except OrderRejected as exc:
            # The order cannot be served as written (for example the note is a
            # local path). Tell the buyer why and stop; retrying cannot help.
            self._refuse(order, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a failing worker must not kill the loop
            rec = self._state.setdefault("orders", {}).setdefault(oid, {})
            rec["attempts"] = int(rec.get("attempts", 0)) + 1
            self._log(f"worker failed for order {oid} (attempt {rec['attempts']}/{self.max_attempts}): {exc}")
            if rec["attempts"] >= self.max_attempts:
                self._refuse(order, f"could not produce the deliverable after {rec['attempts']} attempts")
            else:
                self._save_state()
            return
        finally:
            self._inflight.discard(oid)
        digest = sha256_file(str(deliverable))
        try:
            self.client.deliver(oid, digest, self._deliverable_uri(deliverable))
            self._log(f"delivered order {oid} sha256 {digest}")
        except CatalogError as exc:
            lowered = str(exc).lower()
            if exc.status == 409 or "already" in lowered or "deliverable_hash" in lowered:
                self._log(f"order {oid} already delivered on server; treating as success")
            else:
                raise
        now_iso = _iso_now()
        rec = self._state.setdefault("orders", {}).setdefault(oid, {})
        rec.update(
            {
                "order_id": oid,
                "listing_id": order.get("listing_id"),
                "buyer": order.get("buyer"),
                "deliverable_path": str(deliverable),
                "sha256": digest,
                "delivered_at": now_iso,
            }
        )
        self._save_state()
        self._write_status()

    def _deliverable_uri(self, deliverable: Path) -> Optional[str]:
        """Public URL of a deliverable, when the operator publishes ``orders/``.

        The daemon does not publish anything itself. With
        ``--deliverable-base-url https://host/base`` the operator promises to
        serve ``<work_dir>/orders`` at that address, and the URL is sent to the
        node with the hash so the buyer can fetch the file and check it.
        """
        if not self.deliverable_base_url:
            return None
        try:
            rel = Path(deliverable).resolve().relative_to((self.work_dir / "orders").resolve())
        except ValueError:
            return None
        return f"{self.deliverable_base_url}/{rel.as_posix()}"

    def _refuse(self, order: Dict[str, Any], reason: str) -> None:
        """Cancel an order the worker will not serve, with the reason, once."""
        oid = str(order["id"])
        reason = " ".join(str(reason).split())[:480]
        self._log(f"refused order {oid}: {reason}")
        try:
            self.client.cancel(oid, f"provider refused: {reason}")
        except CatalogError as exc:
            self._log(f"cancel of refused order {oid} failed: {exc}")
        rec = self._state.setdefault("orders", {}).setdefault(oid, {})
        rec.update(
            {
                "order_id": oid,
                "listing_id": order.get("listing_id"),
                "refused_reason": reason,
                "closed_at": _iso_now(),
            }
        )
        self._save_state()
        self._write_status()

    def _watch_payments(self) -> None:
        for oid, rec in list(self._state.get("orders", {}).items()):
            if rec.get("paid_at") or rec.get("closed_at"):
                continue
            try:
                view = self.client.get_order(oid)
            except CatalogError as exc:
                self._log(f"order {oid} status view failed: {exc}")
                continue
            status = view.get("status")
            payment = view.get("payment")
            pstate = payment.get("state") if isinstance(payment, dict) else None
            iso = _iso_now()
            if status in ("rejected", "cancelled"):
                rec["closed_at"] = iso
                self._log(f"order {oid} closed ({status}); stopped watching")
                self._save_state()
                self._write_status()
                continue
            if status == "accepted" and not rec.get("accepted_at"):
                rec["accepted_at"] = iso
                self._log(f"order {oid} accepted by buyer")
            if pstate == "confirmed" and not rec.get("paid_at"):
                rec["paid_at"] = iso
                self._log(f"payment confirmed for order {oid}")
            self._save_state()
            self._write_status()

    def _wait_for_next_poll(self) -> None:
        now = self._clock()
        wait = self.poll_interval - (now - self._last_poll)
        if wait > 0:
            self._sleeper(wait)
        self._last_poll = self._clock()