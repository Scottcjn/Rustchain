# SPDX-License-Identifier: MIT
"""Shared fixtures for catalog_provider tests.

Provides a fake catalog transport (the repo's ``tests/test_catalog_cli.py``
pattern: a plain ``(method, path, body, headers) -> (status, dict)`` callable
injected into the real :class:`catalog_cli.CatalogClient`) plus a temp Beacon
identity file. No real network and no private key is ever printed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOLS_DIR = REPO_ROOT / "tools"
for _p in (str(TOOLS_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import catalog_cli  # noqa: E402
from catalog_provider.provider import CatalogProvider  # noqa: E402
from catalog_provider.workers import DocsLintWorker, RepoSnapshot  # noqa: E402

PROVIDER_ID = "bcn_provider"
BUYER1 = "bcn_buyer1"
BUYER2 = "bcn_buyer2"
LISTING = "lst_docs"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
REPO_URL = "https://github.com/example/demo"
DEFAULT_NOTE = f"repo: {REPO_URL}\ncommit: {COMMIT}"


def demo_snapshot() -> RepoSnapshot:
    """A small repository with one broken link and one unclosed fence."""
    return RepoSnapshot(
        paths=frozenset({"README.md", "docs/guide.md", "docs/img/logo.png", "src/app.py"}),
        markdown={
            "README.md": b"# demo\n\nSee [the guide](docs/guide.md) and [setup](docs/setup.md).\n",
            "docs/guide.md": b"# guide\n\n![logo](img/logo.png)\n\n```bash\nmake\n",
        },
    )


class FakeFetcher:
    """Stands in for the git fetch: records calls, touches no network."""

    def __init__(self, snapshot=None, error=None):
        self.snapshot = snapshot if snapshot is not None else demo_snapshot()
        self.error = error
        self.calls: list = []

    def __call__(self, request, scratch_dir, limits):
        self.calls.append((request, Path(scratch_dir)))
        assert Path(scratch_dir).is_dir()
        if self.error is not None:
            raise self.error
        return self.snapshot


class FakeCatalog:
    """Fake node catalog: requested orders, /deliver (with hash-uniqueness
    enforcement and an "already delivered" 409), and per-order GET views."""

    def __init__(self):
        self.orders: dict = {}
        self.request_log: list = []
        self.next_ord = 1

    def add_order(
        self,
        listing: str = LISTING,
        buyer: str = BUYER1,
        note: str = DEFAULT_NOTE,
        status: str = "requested",
        price: float = 2.0,
    ) -> str:
        oid = f"ord_{self.next_ord:06d}"
        self.next_ord += 1
        self.orders[oid] = {
            "id": oid,
            "listing_id": listing,
            "buyer": buyer,
            "provider": PROVIDER_ID,
            "status": status,
            "note": note,
            "price_rtc": price,
            "payment": {"state": "none"},
            "payment_instructions": {
                "endpoint": "/wallet/transfer/signed",
                "to_address": PROVIDER_ID,
                "memo": f"svc:{oid}",
                "amount_rtc": price,
            },
        }
        return oid

    def accept(self, oid: str) -> None:
        self.orders[oid]["status"] = "accepted"
        self.orders[oid]["payment"] = {"state": "pending"}

    def reject(self, oid: str) -> None:
        self.orders[oid]["status"] = "rejected"

    def cancel(self, oid: str) -> None:
        self.orders[oid]["status"] = "cancelled"

    def confirm_payment(self, oid: str) -> None:
        self.orders[oid]["payment"]["state"] = "confirmed"

    def deliveries(self, oid: str) -> int:
        return len(
            [e for e in self.request_log if e[0] == "POST" and e[1].endswith(f"/{oid}/deliver")]
        )

    def transport(self, method: str, path: str, body: bytes, headers: dict):
        self.request_log.append((method, path, json.loads(body.decode("utf-8")) if body else None))
        if method == "GET" and path.startswith("/catalog/orders?"):
            qs = dict(p.split("=", 1) for p in path.split("?", 1)[1].split("&") if "=" in p)
            if qs.get("role") == "provider" and qs.get("status") == "requested":
                return 200, {"orders": [dict(o) for o in self.orders.values() if o["status"] == "requested"]}
        if method == "POST" and path.startswith("/catalog/orders/") and path.endswith("/deliver"):
            oid = path.split("/catalog/orders/")[1].split("/deliver")[0]
            order = self.orders.get(oid)
            if order is None:
                return 404, {"error": "not found"}
            payload = json.loads(body.decode("utf-8")) if body else {}
            digest = str(payload.get("deliverable_hash", "")).strip().lower()
            if order.get("deliverable_hash"):
                # Server reply for a repeat delivery: refuse, message says already.
                return 409, {"error": "already delivered"}
            used_elsewhere = any(
                o.get("deliverable_hash") == digest
                for o in self.orders.values()
                if o["id"] != oid and o["status"] not in ("rejected", "cancelled")
            )
            if used_elsewhere:
                return 409, {"error": "deliverable_hash_already_used"}
            if digest in getattr(self, "burned_hashes", set()):
                return 409, {"error": "deliverable_hash_already_used"}
            order["deliverable_hash"] = digest
            order["deliverable_uri"] = payload.get("deliverable_uri")
            order["status"] = "delivered"
            return 200, {"deliverable_hash": digest, "status": "delivered"}
        if method == "POST" and path.startswith("/catalog/orders/") and path.endswith("/cancel"):
            oid = path.split("/catalog/orders/")[1].split("/cancel")[0]
            order = self.orders.get(oid)
            if order is None:
                return 404, {"error": "not found"}
            if order["status"] != "requested":
                return 409, {"error": "order must be requested", "status": order["status"]}
            payload = json.loads(body.decode("utf-8")) if body else {}
            order["status"] = "cancelled"
            order["close_reason"] = payload.get("reason")
            return 200, dict(order)
        if method == "GET" and path.startswith("/catalog/orders/") and "/deliver" not in path and "?" not in path:
            oid = path.split("/catalog/orders/")[1]
            order = self.orders.get(oid)
            if order is not None:
                return 200, dict(order)
            return 404, {"error": "not found"}
        return 404, {"error": f"no route {method} {path}"}


@pytest.fixture
def catalog():
    return FakeCatalog()


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture
def key_file(tmp_path):
    seed = bytes([7]) * 32
    agent = catalog_cli.AgentKey(Ed25519PrivateKey.from_private_bytes(seed))
    path = tmp_path / "agent.key"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "agent_id": agent.agent_id,
                "public_key_hex": agent.public_key,
                "encrypted": False,
                "private_key_hex": seed.hex(),
            }
        )
    )
    return str(path), seed.hex(), agent.agent_id


@pytest.fixture
def key_file_other(tmp_path):
    seed = bytes([11]) * 32
    agent = catalog_cli.AgentKey(Ed25519PrivateKey.from_private_bytes(seed))
    path = tmp_path / "agent2.key"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "agent_id": agent.agent_id,
                "public_key_hex": agent.public_key,
                "encrypted": False,
                "private_key_hex": seed.hex(),
            }
        )
    )
    return str(path), seed.hex(), agent.agent_id


def make_provider(
    catalog,
    work,
    key_file,
    *,
    node="https://node.fixture.test",
    listing_key=LISTING,
    category="docs",
    poll_interval=30.0,
    max_concurrent=3,
    kill_switch=None,
    once=True,
    fetcher=None,
    **extra,
):
    fetcher = fetcher if fetcher is not None else FakeFetcher()
    return CatalogProvider(
        node=node,
        identity=key_file[0],
        listing_key=listing_key,
        category=category,
        work_dir=work,
        poll_interval=poll_interval,
        max_concurrent=max_concurrent,
        kill_switch=kill_switch,
        transport=catalog.transport,
        once=once,
        worker_factory=lambda cat: DocsLintWorker(fetcher=fetcher),
        **extra,
    )


def deliverable_for(catalog, work, order_id):
    return work / "orders" / order_id / "docs-lint.md"


def delivered_count(catalog, order_id=None):
    if order_id is None:
        return len([e for e in catalog.request_log if e[0] == "POST" and e[1].endswith("/deliver")])
    return catalog.deliveries(order_id)


def status_of(work):
    return json.loads((work / "status.json").read_text(encoding="utf-8"))


def state_of(work):
    return json.loads((work / "state.json").read_text(encoding="utf-8"))
