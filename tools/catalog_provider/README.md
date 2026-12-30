# catalog_provider — unattended RustChain catalog provider daemon

Watches `GET /catalog/orders?role=provider&status=requested` for one configured
listing, does the work with a pluggable `Worker`, posts the deliverable's
sha256 to `POST /catalog/orders/<id>/deliver` through the shared
`tools/catalog_cli.py` client (the Beacon signature is **not** re-implemented),
records per-order state on disk so a restart never re-delivers a live order, and
watches accepted orders until the buyer's payment reads `confirmed` on the
ledger.

Shipped worker: `DocsLintWorker`, a mechanical lint of a repository's
markdown. See [What the worker does](#what-the-worker-does) below.

Requires Python 3.9+, stdlib + `cryptography`, `git` on `PATH`, and the repo's
`tools/catalog_cli.py` on the import path (it is a sibling of this package).

## What the worker does

The buyer puts a **public https git repository and a full commit hash** in the
order note:

```text
repo: https://github.com/owner/name
commit: 0123456789abcdef0123456789abcdef01234567
```

The worker fetches that one commit and writes `docs-lint.md`, which lists:

- relative links and images in markdown files whose target path is not in the
  repository at that commit;
- fenced code blocks that are opened and never closed.

That is all it checks. It does not check external URLs, heading anchors,
spelling, or whether the documentation is right, and it uses no model. Same
repository, commit and order id give the same bytes and the same sha256. (The
order id is in the report because the node lets one deliverable hash settle
only one order.)

### What a buyer can and cannot make the provider do

The note is written by a stranger, so:

- **Local paths are refused.** Only `https://` URLs on an allowed host
  (`github.com`, `gitlab.com`, `codeberg.org`, `bitbucket.org` by default) with
  no user name, password, port, query or fragment are accepted, and the commit
  must be a full 40- or 64-character hash. Anything else is never fetched: the
  daemon cancels the order with the reason so the buyer can see it.
- **Nothing from the repository is checked out.** The commit is fetched
  (`git fetch --depth 1`, https only, no submodules, no hooks, no user or
  system git config) into a new bare repository under
  `<work_dir>/orders/<order_id>/fetch/`. File names come from `git ls-tree`
  and markdown text from `git cat-file`. Symlinks in the repository are never
  followed. The fetch directory is deleted when the order is done.
- **Limits** (`workers.Limits`): 50 MB download, 120 s fetch, 20,000 files,
  2,000 markdown files, 1 MB per markdown file, 20 MB of markdown in total.
  Over a limit, the order is cancelled with the reason.
- A fetch that fails for another reason (network down, unknown commit) is
  tried again on later polls, three times in all, then the order is cancelled.

The provider's machine still makes an outbound https request to the named
host for each order. Run the daemon as an unprivileged user.

## How the buyer gets the report

`POST /catalog/orders/<id>/deliver` carries the report's sha256, and
optionally a link. **The daemon does not publish the report anywhere.**
Getting the file to the buyer is the operator's step:

- If you serve `<work_dir>/orders/` over https yourself (any static file
  server), start the daemon with `--deliverable-base-url https://your.host/base`.
  The daemon then sends `https://your.host/base/<order_id>/docs-lint.md` to the
  node as `deliverable_uri` with the hash. The buyer downloads it and checks
  `sha256sum docs-lint.md` against the order's `deliverable_hash`. The daemon
  does not check that the URL works.
- Without that flag only the hash is sent, and you must get
  `<work_dir>/orders/<order_id>/docs-lint.md` to the buyer some other way. A
  buyer who cannot get the file has no reason to accept the order.

## Run

From the repo root (`tools` must be importable as a package — `tools/__init__.py`
already exists):

```bash
set PYTHONPATH=tools
python -m catalog_provider --category docs --poll-interval 30 --once
```

Or, as a script (the `__main__` module repairs `sys.path` itself):

```bash
python tools/catalog_provider/__main__.py --category docs --once
```

Full flag set:

```text
--config PATH          JSON or TOML config file (flags override file values)
--node URL             catalog node URL (default $RUSTCHAIN_NODE or https://rustchain.org)
--identity PATH        Beacon agent key file (default $BEACON_IDENTITY_PATH or
                       ~/.beacon/identity/agent.key). Loaded exactly like catalog_cli.py.
--listing-key ID       only take orders for this listing id
--category review|docs|testing   listing category the worker serves (default docs)
--work-dir DIR         deliverables, state.json, status.json, provider.log
                       (default catalog_provider_work)
--poll-interval SECONDS  minimum seconds between polls (default 30)
--max-concurrent N     max in-flight orders (default 3)
--kill-switch PATH     file whose presence exits the daemon with code 0
--deliverable-base-url URL  https address where YOU serve <work-dir>/orders; sent
                       to the node with each hash (see "How the buyer gets the report")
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
  "category": "docs",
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
3. Each requested order for `--listing-key` → `DocsLintWorker` writes
   `<work_dir>/orders/<order_id>/docs-lint.md`, sha256 is computed, `POST
   /catalog/orders/<id>/deliver` is called once. A server "already delivered"
   reply (409/`already`/`deliverable_hash`) is treated as success. An order
   the worker refuses is cancelled with `POST /catalog/orders/<id>/cancel`
   and a reason, and is not looked at again.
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
recovered, refused orders cancelled and not retried, and the private-key string
never appearing in capsys output. `test_docs_lint_worker.py` covers the worker:
which notes are refused, the two lint rules, the limits, and reading a commit
from a git object store without checking it out. No test uses the network: the
fetch step is replaced by a fake or by a small repository built with local git
commands.