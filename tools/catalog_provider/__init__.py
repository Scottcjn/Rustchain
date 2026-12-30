# SPDX-License-Identifier: MIT
"""catalog_provider: an unattended provider daemon for the RustChain service catalog.

The daemon watches ``GET /catalog/orders?role=provider&status=requested`` for a
configured listing, dispatches each requested order to a pluggable ``Worker``,
delivers the artifact's sha256 via ``POST /catalog/orders/<id>/deliver`` using
the shared :mod:`catalog_cli` client (no auth re-implementation), records state
on disk so a restart never re-delivers a live order, and watches accepted
orders until the buyer's payment is ``confirmed`` on the ledger.

Run with ``python -m catalog_provider`` from the repo root with ``tools`` on
``PYTHONPATH`` (the ``__main__`` module also repairs ``sys.path`` when invoked
as a script).
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make the sibling ``catalog_cli.py`` importable regardless of cwd.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from catalog_cli import AgentKey, CatalogClient, CatalogError, sha256_file  # noqa: E402

__all__ = ["AgentKey", "CatalogClient", "CatalogError", "sha256_file"]
__version__ = "1.0.0"