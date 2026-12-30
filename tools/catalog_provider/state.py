# SPDX-License-Identifier: MIT
"""Durable on-disk state for the catalog provider daemon.

One JSON file holds every order the daemon has touched. The rules that
make restarts safe:

- **Atomic writes.** Every save writes a temp file in the same directory,
  fsyncs it, then ``os.replace``s it over the state file and fsyncs the
  directory. A crash mid-save leaves either the old or the new state,
  never a torn file.
- **Checkpoint after each transition.** Every mutation goes through
  :meth:`StateStore.transition`, which records history and saves before
  returning. In particular the daemon records ``worked`` (deliverable
  written, sha256 known) *before* it calls ``/deliver``, so a crash
  between the deliverable write and the API call resumes by delivering
  the recorded hash instead of re-running the worker or double-delivering.
- **Single instance, leases as crash markers.** One daemon per state
  file, enforced by an exclusive non-blocking ``flock`` held for the
  daemon's lifetime (:class:`InstanceLock`); a second daemon on the same
  state file refuses to cycle instead of racing the first. The owner id
  is generated once and persisted in the state file, so it is stable
  across restarts. Within that single instance, a per-order lease
  (owner, heartbeat, expiry) marks work in progress: when a lease
  expires (crashed worker, killed daemon),
  :meth:`StateStore.reclaim_expired` clears it — an order with no
  checkpointed deliverable returns to ``pending`` to be reworked, while
  a ``worked`` order with a recorded ``deliverable_sha256`` **stays**
  ``worked`` so the daemon's reconcile step can resolve its unknown
  delivery outcome against the catalog. Moving it to ``pending`` would
  strand it: the catalog no longer lists a delivered order as
  ``requested``, so neither reconcile nor the payment watch would ever
  see it again.
- **Fail closed on corruption.** If the state file exists but does not
  parse, loading raises :class:`StateError` and the daemon refuses to
  start. Starting from empty state could redeliver live orders; refusing
  to start cannot.

State never contains key material, prices or RTC amounts — only order
ids, buyer ids, hashes, timestamps and status. The clock is injectable
(``now_fn``) so lease expiry is testable without sleeping.
"""

from __future__ import annotations

import json
import os
import time
import uuid

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Unix; lock degrades to no-op
    fcntl = None  # type: ignore[assignment]
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Order lifecycle (local view; the catalog is the source of truth and the
# daemon reconciles against it):
#   pending -> leased -> worked -> delivered -> accepted -> paid
# Terminal side states: rejected, cancelled, failed, hash_conflict.
TERMINAL = ("paid", "rejected", "cancelled", "failed", "hash_conflict")


class StateError(Exception):
    """State file is unreadable or corrupt; the daemon must not start."""


class InstanceLock:
    """Exclusive single-instance lock for one state file (``flock``).

    Held for the daemon's lifetime. ``acquire()`` is non-blocking and
    returns False when another live process already holds it, so a
    second daemon on the same state file fails fast instead of racing
    state writes. The lock is released by the OS if the holder dies,
    so a crash never wedges the next start. On platforms without
    ``fcntl`` this degrades to a no-op (documented, not silent: the
    daemon logs it) — run one instance per state file there.
    """

    def __init__(self, state_path: Path):
        self.lock_path = Path(str(state_path) + ".lock")
        self._fh = None

    @property
    def supported(self) -> bool:
        return fcntl is not None

    def acquire(self) -> bool:
        if self._fh is not None:
            return True  # already held by this process
        if fcntl is None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._fh.close()
            self._fh = None


class StateStore:
    """JSON order state with atomic checkpoints and durable leases."""

    def __init__(self, path: Path, now_fn: Callable[[], float] = time.time):
        self.path = Path(path)
        self._now = now_fn
        self._data: Dict[str, Any] = {"version": 1, "orders": {}}
        self.load()

    # -- persistence -----------------------------------------------------

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError(
                f"state file {self.path} is unreadable ({exc}); refusing "
                "to start from empty state, which could redeliver live "
                "orders. Inspect or move the file aside manually.") from None
        if not isinstance(data, dict) or not isinstance(data.get("orders"), dict):
            raise StateError(f"state file {self.path} has an unexpected shape")
        self._data = data

    def save(self) -> None:
        """Atomically replace the state file (tmp + fsync + rename)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}")
        payload = json.dumps(self._data, indent=2, sort_keys=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        try:  # fsync the directory so the rename itself is durable
            fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass  # some filesystems refuse directory fsync; rename still atomic

    def owner_id(self) -> str:
        """Stable owner id for this state file, generated once, persisted.

        A fresh random id per restart made lease ownership meaningless
        (a restarted daemon could not recognise its own leases); the id
        now lives in the state file and survives restarts.
        """
        owner = self._data.get("owner_id")
        if not owner:
            owner = f"provider-{uuid.uuid4().hex[:8]}"
            self._data["owner_id"] = owner
            self.save()
        return owner

    # -- orders ----------------------------------------------------------

    @property
    def orders(self) -> Dict[str, Dict[str, Any]]:
        return self._data["orders"]

    def get(self, order_id: str) -> Optional[Dict[str, Any]]:
        return self.orders.get(order_id)

    def ensure(self, order_id: str, buyer: str = "", listing_id: str = "") -> Dict[str, Any]:
        """Return the record for ``order_id``, creating (and saving) it if new."""
        rec = self.orders.get(order_id)
        if rec is None:
            rec = {
                "status": "pending",
                "buyer": buyer,
                "listing_id": listing_id,
                "attempts": 0,
                "deliverable_sha256": None,
                "deliverable_path": None,
                "lease": None,
                "payment": {"state": None, "tx_hash": None, "memo": None,
                            "confirmed_at": None},
                "history": [],
            }
            self.orders[order_id] = rec
            self._record(rec, "seen")
            self.save()
        else:
            if buyer and not rec.get("buyer"):
                rec["buyer"] = buyer
            if listing_id and not rec.get("listing_id"):
                rec["listing_id"] = listing_id
        return rec

    def _record(self, rec: Dict[str, Any], event: str, detail: str = "") -> None:
        rec["history"].append({"ts": self._now(), "event": event, "detail": detail})

    def transition(self, order_id: str, status: str, detail: str = "",
                   **fields: Any) -> Dict[str, Any]:
        """Set status (+fields), append history, checkpoint to disk."""
        rec = self.ensure(order_id)
        rec["status"] = status
        rec.update(fields)
        self._record(rec, status, detail)
        self.save()
        return rec

    def note(self, order_id: str, event: str, detail: str = "") -> None:
        rec = self.ensure(order_id)
        self._record(rec, event, detail)
        self.save()

    # -- leases ----------------------------------------------------------

    def acquire_lease(self, order_id: str, owner: str, ttl_s: float) -> bool:
        """Take the lease if free or expired. Returns True on success."""
        rec = self.ensure(order_id)
        now = self._now()
        lease = rec.get("lease")
        if lease and lease.get("expires_at", 0) > now and lease.get("owner") != owner:
            return False
        rec["lease"] = {
            "owner": owner,
            "token": uuid.uuid4().hex,
            "acquired_at": now,
            "heartbeat_at": now,
            "expires_at": now + ttl_s,
        }
        if rec["status"] in ("pending", "leased"):
            rec["status"] = "leased"
        self._record(rec, "lease-acquired", owner)
        self.save()
        return True

    def heartbeat(self, order_id: str, owner: str, ttl_s: float) -> bool:
        """Extend a live lease we own. False if the lease was lost."""
        rec = self.get(order_id)
        if not rec or not rec.get("lease") or rec["lease"].get("owner") != owner:
            return False
        now = self._now()
        rec["lease"]["heartbeat_at"] = now
        rec["lease"]["expires_at"] = now + ttl_s
        self.save()
        return True

    def release_lease(self, order_id: str, owner: str) -> None:
        rec = self.get(order_id)
        if rec and rec.get("lease") and rec["lease"].get("owner") == owner:
            rec["lease"] = None
            self.save()

    def reclaim_expired(self) -> List[str]:
        """Clear expired leases. Returns the affected order ids.

        An order with no checkpointed deliverable returns to ``pending``
        to be reworked. A ``worked`` order with a recorded
        ``deliverable_sha256`` stays ``worked``: its ``/deliver`` outcome
        is unknown (crash or lost response), the catalog may already
        show it delivered, and only the reconcile step — which scans
        ``worked`` — can resolve it and hand it to the payment watch.
        Returning it to ``pending`` stranded exactly those orders.
        """
        now = self._now()
        reclaimed = []
        for order_id, rec in self.orders.items():
            lease = rec.get("lease")
            if lease and lease.get("expires_at", 0) <= now \
                    and rec["status"] in ("leased", "worked"):
                rec["lease"] = None
                if rec["status"] == "worked" and rec.get("deliverable_sha256"):
                    detail = ("expired lease cleared; kept worked for "
                              "reconcile (deliverable checkpointed)")
                else:
                    rec["status"] = "pending"
                    detail = f"previous owner {lease.get('owner')}"
                self._record(rec, "lease-reclaimed", detail)
                reclaimed.append(order_id)
        if reclaimed:
            self.save()
        return reclaimed

    def active_leases(self, owner: Optional[str] = None) -> int:
        now = self._now()
        count = 0
        for rec in self.orders.values():
            lease = rec.get("lease")
            if lease and lease.get("expires_at", 0) > now:
                if owner is None or lease.get("owner") == owner:
                    count += 1
        return count

    # -- status counts ---------------------------------------------------

    def counts(self) -> Dict[str, Any]:
        """Counts only — never RTC totals (the catalog's work-not-volume rule)."""
        delivered = accepted = paid = 0
        buyers_accepted = set()
        buyers_paid = set()
        for rec in self.orders.values():
            status = rec["status"]
            if status in ("delivered", "accepted", "paid"):
                delivered += 1
            if status in ("accepted", "paid"):
                accepted += 1
                if rec.get("buyer"):
                    buyers_accepted.add(rec["buyer"])
            if status == "paid":
                paid += 1
                if rec.get("buyer"):
                    buyers_paid.add(rec["buyer"])
        return {
            "orders_delivered": delivered,
            "orders_accepted": accepted,
            "orders_paid": paid,
            "distinct_buyers_accepted": len(buyers_accepted),
            "distinct_paying_buyers": len(buyers_paid),
        }
