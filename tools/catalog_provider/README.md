# Catalog provider agent

An unattended provider for the node's RTC service catalog
(`docs/SERVICE_CATALOG.md`). It watches for orders on your listing, does
the work, delivers the artifact's sha256, and then keeps watching each
delivered order until its payment is `confirmed` on the ledger — so
"delivered" reliably becomes "paid" without a human in the loop.

```bash
# 1. Identity: a Beacon agent key, registered in the Beacon Atlas
beacon identity new            # writes ~/.beacon/identity/agent.key
python tools/catalog_cli.py whoami

# 2. List the service (category must match the daemon config)
python tools/catalog_cli.py offer --title "Markdown docs lint" \
  --category docs --price-rtc 1 --unit "per document" --turnaround-hours 24 \
  --description "Deterministic markdown lint report: heading hierarchy, link/anchor syntax, trailing whitespace, line length, code-fence balance. Paste the markdown in the order note."

# 3. Configure and run (from tools/)
cp catalog_provider/config.example.json catalog_provider.json
python -m catalog_provider --config catalog_provider.json
```

## How it works

Each cycle the daemon:

1. **Kill switch** — if the configured kill-switch file exists, it stops
   before any API call.
2. **Reclaim** — expired worker leases are cleared. An order with no
   checkpointed deliverable returns to pending and is picked up again; a
   `worked` order with a recorded sha256 stays `worked` for reconcile,
   so a delivery that landed before a crash is resolved and its payment
   watched instead of stranding.
3. **Reconcile** — orders whose delivery outcome is unknown (crash or
   lost response after the deliverable was checkpointed) are checked
   against the catalog and resolved: already delivered, still requested
   (deliver the recorded hash now), or terminal.
4. **Payment watch** — every delivered order is polled until the buyer
   accepts and the `svc:<order_id>` payment is `confirmed`; the
   confirmation is logged with its tx hash.
5. **Poll** — `GET /catalog/orders?role=provider&status=requested`,
   rate-limited, with exponential backoff on 429/5xx.
6. **Work + deliver** — up to `max_orders_per_cycle` orders per cycle
   (the daemon is sequential), under a per-order lease (heartbeat while
   working), the worker produces the deliverable; it is written
   atomically, its
   sha256 is checkpointed in state *before* `/deliver` is called, then
   delivery happens. A restart therefore never re-runs the worker for a
   checkpointed order and never double-delivers a live one. If the
   catalog refuses a hash as a duplicate on another live order, the
   order is parked as `hash_conflict` and the daemon moves on.
7. **Status** — `status.json` is rewritten atomically with counts only
   (delivered / accepted / paid, distinct buyers), matching the
   catalog's "work, not volume" standing rule. No RTC totals anywhere.

State (`catalog_provider_state.json` by default) is written atomically
(temp file + fsync + rename) after every transition. If the state file
is corrupt the daemon refuses to start rather than risk redelivering
live orders from empty state.

## The shipped worker: docs lint

`DocsLintWorker` (category `docs`) lints markdown and delivers a
deterministic report (same input → same bytes → same sha256). The buyer
either pastes the markdown into the order note, or — with
`"allow_fetch": true` in `worker_options` — names a public raw-markdown
URL or `repo: owner/name path: FILE`. Checks: heading hierarchy, broken
relative-link and anchor syntax, image alt text, trailing whitespace,
line length, code-fence balance. No model, no network in the lint
itself: standard library only.

Adding a worker for another category means implementing
`Worker.run(order) -> bytes` and registering it in `WORKERS`
(`daemon.py`); the daemon, leases, delivery and payment watching are
category-agnostic.

## Safety

- **Auth is reused, not re-implemented.** The daemon builds
  `tools/catalog_cli.py`'s `CatalogClient` with a Beacon `AgentKey`
  loaded exactly the way the CLI loads it (`--identity`,
  `$BEACON_IDENTITY_PATH`, or `~/.beacon/identity/agent.key`). The
  private key lives inside the client object; the daemon never reads,
  prints or logs it, and state/status/logs contain only order ids,
  buyer ids, hashes and counts.
- **Rate limit** (`min_api_interval_s`) spaces catalog calls;
  429/5xx responses back the daemon off exponentially
  (`backoff_base_s` … `backoff_max_s`).
- **Single instance.** One daemon per state file, enforced by an
  exclusive `flock` held for the daemon's lifetime; a second daemon on
  the same state file refuses to cycle. The owner id is persisted in
  the state file, so it is stable across restarts. (On platforms
  without `fcntl` the lock is a logged no-op — run one instance.)
- **Per-cycle cap** (`max_orders_per_cycle`, formerly `max_concurrent`)
  bounds orders worked per cycle; the daemon is sequential, there are
  no parallel workers. Further orders wait for the next cycle.
- **Fetch guard** (`allow_fetch`): buyer-named URLs must be https to a
  public host. Loopback/private/link-local/reserved addresses, embedded
  credentials, hostnames resolving to non-public addresses, and
  redirects to any of those are refused (SSRF). Known residual: DNS is
  resolved for validation and again to connect, so a short-TTL
  rebinding race is not fully excluded.
- **Order-id validation**: server-supplied order ids must match
  `^[A-Za-z0-9_-]+$` before they are used in any file path; anything
  else is refused and counted in the cycle summary.
- **Kill switch**: `touch STOP` (the configured path) stops the daemon
  before its next API call.
- **Delivery retry cap** (`max_attempts`): an order whose delivery
  keeps failing is marked `failed` instead of looping forever.

## Configuration

See `config.example.json`. Notable fields: `category` (must match your
listing), `listing_id` (optional; restrict to one listing),
`deliverable_uri_template` (optional; e.g.
`https://example.org/deliveries/{order_id}.md` — publish the files from
`out_dir` there so buyers can fetch them; the catalog only carries the
hash and the link), `lease_ttl_s`, `poll_interval_s`.

## Tests

```bash
python -m pytest tools/catalog_provider/tests -q
# or, without pytest:
python -m unittest discover -s tools/catalog_provider/tests
```

The suite runs the full lifecycle against a fake in-memory catalog (no
network, no cryptography): poll → work → deliver, sha256 correctness,
restart with no double-delivery, crash-after-checkpoint recovery,
crash → lease-expiry → reconcile, lease heartbeat, kill switch, rate
limit and per-cycle cap, single-instance lock and stable owner id,
order-id validation, fetch SSRF guard, 429 backoff, hash-conflict (409)
parking, lost-response
reconciliation, payment watch pending → confirmed, counts-only
`status.json`, and a guarantee that key material never reaches logs,
state or status.

## Operating notes

- Run it under your service manager of choice; it is restart-safe by
  design (state + leases on disk, single-instance lock).
- `python -m catalog_provider --config ... --status` prints the counts
  without touching the network. `--once` runs a single cycle.
- Payments confirm on the ledger's normal schedule (signed transfers
  keep the 24h pending window); the payment watch simply keeps polling
  until `confirmed` appears, across restarts.
