# SPDX-License-Identifier: MIT
"""tools/catalog_provider: an unattended provider for the RustChain catalog.

Polls ``GET /catalog/orders?role=provider&status=requested``, does the
work with a pluggable :class:`~.worker.Worker` (a deterministic docs-lint
worker ships in :mod:`.docs_lint_worker`), delivers the sha256 of the
artifact, and then watches each delivered order until its payment is
``confirmed`` on the ledger — exposing counts only in ``status.json``.

Restart safety is the design center: durable leases with heartbeat and
expiry reclaim, atomic state checkpoints after every transition (the
deliverable hash is recorded before ``/deliver`` is called), a kill
switch file, rate limiting, a concurrency cap, and reconciliation
against the catalog whenever a delivery response is ambiguous, so a
restart never double-delivers a live order.

Auth is reused, not re-implemented: the daemon builds
``tools/catalog_cli.py``'s ``CatalogClient`` with a Beacon ``AgentKey``
loaded exactly the way the CLI loads it. Private keys are never printed
or logged. See README.md in this directory for run instructions.
"""

from .daemon import ProviderConfig, ProviderDaemon, WORKERS
from .docs_lint_worker import DocsLintWorker
from .state import StateError, StateStore
from .worker import Worker, WorkerError

__all__ = [
    "DocsLintWorker",
    "ProviderConfig",
    "ProviderDaemon",
    "StateError",
    "StateStore",
    "WORKERS",
    "Worker",
    "WorkerError",
]
