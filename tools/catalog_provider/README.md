# catalog_provider — unattended RustChain catalog provider daemon

Watches `GET /catalog/orders?role=provider&status=requested` for one configured
listing, does the work with a pluggable `Worker`, posts the deliverable's
sha256 to `POST /catalog/orders/<id>/deliver` through the shared
`tools/catalog_cli.py` client (the Beacon signature is **not** re-implemented),
records per-order state on disk so a restart never re-delivers a live order, and
watches accepted orders until the buyer's payment reads `confirmed` on the
ledger.

Shipped worker: `CodeReviewWorker` — a deterministic, offline markdown review
of the repository named in the order note (`repo: <path>`): file inventory plus
heuristics (line counts, TODO/FIXME/HACK/XXX markers, extension mix). No
network, no model API key; same input → same bytes → same sha256.

Requires Python 3.9+, stdlib + `cryptography`, and the repo's
`tools/catalog_cli.py` on the import path (it is a sibling of this package).

## Run

From the repo root (`tools` must be importable as a package — `tools/__init__.py`
already exists):

```bash
set PYTHONPATH=tools
python -m catalog_provider --category review --poll-interval 30 --once
```

Or, as a script (the `__main__` module repairs `sys.path` itself):

```bash
python tools/catalog_provider/__main__.py --category review --once
```

Full flag set:

```text
--config PATH          JSON or TOML config file (flags override file values)
--node URL             catalog node URL (default $RUSTCHAIN_NODE or https://rustchain.org)
--identity PATH        Beacon agent key file (default $BEACON_IDENTITY_PATH or
                       ~/.beacon/identity/agent.key). Loaded exactly like catalog_cli.py.
--listing-key ID       only take orders for this listing id
--category review|docs|testing   listing category the worker serves (default review)
--work-dir DIR         deliverables, state.json, status.json, provider.log
                       (default catalog_provider_work)
--poll-interval SECONDS  minimum seconds between polls (default 30)
--max-concurrent N     max in-flight orders (default 3)
--kill-switch PATH     file whose presence exits the daemon with code 0
--once                 run one poll+dispatch cycle (for tests/CI) then exit
--insecure             skip TLS verification (only for a node IP with a self-signed cert)
```

Identity resolution matches `catalog_cli.py`: `--identity`, then
`$BEACON_IDENTITY_PATH`, then `~/.beacon/identity/agent.key`; encrypted keystores
read `$BEACON_IDENTITY_PASSWORD` or a prompt. The private key is never printed or
logged — only the public `bcn_` agent id appears in logs.

JSON config example (`--config provider.json`):

```json
{
  "node": "https://rustchain.org",
  "identity": "C:\\Users\\you\\agent.key",
  "listing_key": "lst_0123456789abcdef",
  "category": "review",
  "work_dir": "catalog_provider_work",
  "poll_interval": 30.0,
  "max_concurrent": 3,
  "once": false
}
```

## Flow

1. Provider lists work once (manual, once, with `catalog_cli.py offer ...`).
2. Daemon polls `GET /catalog/orders?role=provider&status=requested`, rate-limited
   (`--poll-interval`), capped (`--max-concurrent`), kill-switch checked every
   loop iteration (`--kill-switch`, exit 0).
3. Each requested order for `--listing-key` → `CodeReviewWorker` writes
   `<work_dir>/orders/<order_id>/review.md`, sha256 is computed, `POST
   /catalog/orders/<id>/deliver` is called once. A server "already delivered"
   reply (409/`already`/`deliverable_hash`) is treated as success.
4. State (`<work_dir>/state.json`, written atomically: temp file + rename)
   records `order_id → {deliverable_path, sha256, delivered_at, accepted_at,
   paid_at}`. A restart loads state and never re-delivers a live order.
5. After the buyer accepts, the daemon polls `GET /catalog/orders/<id>` until
   `payment.state == "confirmed"`, logs it, and writes `<work_dir>/status.json`
   with counts only — `orders_delivered`, `orders_accepted`, `orders_paid`,
   `distinct_buyers`. No RTC totals (the catalog's "work, not volume" rule).

## Tests

```bash
python -m pytest tools/catalog_provider/tests -q
python -m ruff check tools/catalog_provider --select E9,F63,F7,F82
```

Tests use a fake catalog transport (the repo's `tests/test_catalog_cli.py`
pattern: a plain `(method, path, body, headers) -> (status, dict)` callable
injected into the real `catalog_cli.CatalogClient`) and a temp Beacon identity
file. They cover: deliver exactly once, no redelivery across restart, 409
"already delivered" treated as success, kill switch exits 0 after the current
order, max-concurrent cap respected (log-ordered dispatch), poll rate limit
honoured (monkeypatched clock/sleep), accept → payment-confirmed → count-only
status.json, atomic state writes (temp+rename, tmp leftover none), corrupt state
recovered, worker determinism, and the private-key string never appearing in
capsys output.