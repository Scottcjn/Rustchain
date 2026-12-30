# SPDX-License-Identifier: MIT
"""``python -m catalog_provider`` entry point.

Run from the repo root with ``tools`` on ``PYTHONPATH``::

    set PYTHONPATH=tools
    python -m catalog_provider --category docs --poll-interval 30 --once

The module also repairs ``sys.path`` so the ``__main__.py`` script runs from the
repo root as ``python tools/catalog_provider/__main__.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Make the sibling package importable when run as a plain script.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from catalog_cli import DEFAULT_NODE  # noqa: E402

from catalog_provider.provider import (  # noqa: E402
    CATEGORIES,
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_WORK_DIR,
    CatalogProvider,
)


def _default_identity() -> str:
    return os.environ.get("BEACON_IDENTITY_PATH", "")


def load_config(path: str) -> dict:
    """Load a JSON or TOML config file (TOML needs Python 3.11+ tomllib)."""
    p = Path(path).expanduser()
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        return json.loads(text)
    if p.suffix.lower() in (".toml", ".tml"):
        try:
            import tomllib  # Python 3.11+
        except ImportError:
            raise SystemExit("TOML config requires Python 3.11+ (tomllib) or a JSON config")
        return tomllib.loads(text)
    raise SystemExit(f"unsupported config format: {p.suffix}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catalog_provider",
        description="Unattended RustChain catalog provider daemon (bounty #17184).",
    )
    parser.add_argument("--config", help="JSON or TOML config file (flags override file values)")
    parser.add_argument("--node", default=None, help=f"catalog node URL (default $RUSTCHAIN_NODE or {DEFAULT_NODE})")
    parser.add_argument("--identity", default=None, help="Beacon agent key file (default $BEACON_IDENTITY_PATH or ~/.beacon/identity/agent.key)")
    parser.add_argument("--listing-key", default=None, help="only take orders for this listing id")
    parser.add_argument("--category", default="docs", choices=CATEGORIES, help="listing category the worker serves (default docs)")
    parser.add_argument("--deliverable-base-url", default=None, help="https URL where YOU serve <work-dir>/orders; sent to the node with each hash so buyers can fetch the report. The daemon does not publish anything itself.")
    parser.add_argument("--work-dir", default=str(DEFAULT_WORK_DIR), help="directory for deliverables, state.json, status.json (default catalog_provider_work)")
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL, help="minimum seconds between polls (default 30)")
    parser.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT, help="max in-flight orders (default 3)")
    parser.add_argument("--kill-switch", default=None, help="file whose presence exits the daemon with code 0")
    parser.add_argument("--once", action="store_true", help="run one poll+dispatch cycle (for tests/CI) then exit")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification (only for a node IP with a self-signed cert)")
    return parser


def main(argv: list = None) -> int:
    args = build_parser().parse_args(argv)

    config = {}
    if args.config:
        config = load_config(args.config)

    node = args.node or config.get("node") or os.environ.get("RUSTCHAIN_NODE") or DEFAULT_NODE
    identity = args.identity or config.get("identity") or _default_identity()
    listing_key = args.listing_key or config.get("listing_key")
    category = args.category or config.get("category") or "docs"
    work_dir = Path(args.work_dir or config.get("work_dir", str(DEFAULT_WORK_DIR)))
    poll_interval = args.poll_interval if args.poll_interval is not None else config.get("poll_interval", DEFAULT_POLL_INTERVAL)
    max_concurrent = args.max_concurrent if args.max_concurrent is not None else config.get("max_concurrent", DEFAULT_MAX_CONCURRENT)
    kill_switch = Path(args.kill_switch) if args.kill_switch else (Path(config["kill_switch"]) if config.get("kill_switch") else None)
    once = args.once or bool(config.get("once", False))
    insecure = args.insecure or bool(config.get("insecure", False))

    if kill_switch is not None and not isinstance(kill_switch, Path):
        kill_switch = Path(str(kill_switch))

    import catalog_cli

    transport = None
    if insecure:
        transport = catalog_cli.urllib_transport(node, insecure=True)

    provider = CatalogProvider(
        node=node,
        identity=identity or None,
        listing_key=listing_key,
        category=category,
        work_dir=work_dir,
        poll_interval=float(poll_interval),
        max_concurrent=int(max_concurrent),
        kill_switch=kill_switch,
        transport=transport,
        once=once,
        deliverable_base_url=args.deliverable_base_url or config.get("deliverable_base_url") or None,
    )
    return provider.run()


if __name__ == "__main__":
    sys.exit(main())