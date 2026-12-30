# SPDX-License-Identifier: MIT
"""The Worker interface: turn one catalog order into deliverable bytes.

A worker is the only part of the provider that does the actual job. The
daemon owns polling, leases, state, delivery and payment watching; a worker
owns exactly one thing: given the order dict the catalog returned (id,
listing_id, buyer, note, ...), produce the deliverable as ``bytes``.

Workers must be deterministic for a given order: the daemon records the
deliverable's sha256 in its state before calling ``/deliver``, and after a
crash it reuses the recorded file instead of re-running the worker, so a
worker that returned different bytes on a re-run would still be safe — but
deterministic output keeps the delivered hash meaningful to the buyer, who
can re-derive it from the artifact they receive.

Workers never see the provider's private key, never talk to the catalog,
and never write daemon state. Raise :class:`WorkerError` for an order the
worker cannot fulfil (bad note, unsupported input); the daemon records the
failure and moves on to the next order.
"""

from __future__ import annotations

import abc
from typing import Any, Dict


class WorkerError(Exception):
    """The worker cannot fulfil this order (the daemon records and skips it)."""


class Worker(abc.ABC):
    """Pluggable job performer for one catalog category.

    Subclasses set ``category`` (a catalog category such as ``"docs"``) and
    implement :meth:`run`. ``name`` is used in logs and state history.
    """

    category: str = ""
    name: str = "worker"

    @abc.abstractmethod
    def run(self, order: Dict[str, Any]) -> bytes:
        """Produce the deliverable for ``order`` as bytes.

        ``order`` is the catalog's order dict as returned to the provider
        (signed view: includes ``note`` and ``buyer``). Raise
        :class:`WorkerError` if the order cannot be fulfilled.
        """
        raise NotImplementedError
