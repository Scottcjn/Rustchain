# RustChain Governance UI (bounty #50)

Self-contained, static single-page UI for the on-chain governance system
(`node/governance.py` server routes). No build step, no secrets, no server
code: open `index.html` from any static file server (the page is plain
HTML + JS).

## Serving

```
python -m http.server 8080 -d web/governance_ui
# or any static file server; the page works from any origin.
```

The page talks to the RustChain node's governance endpoints. The node base
URL defaults to the public node `https://50.28.86.131` (editable on the
page). The canonical routes are `/api/governance/*`, with a transparent
fallback to the legacy `/governance/*` paths for older deployments.

`list`/`show` (`GET /api/governance/proposals`,
`GET /api/governance/proposal/<id>`) are admin-key gated on some
deployments; paste an `X-Admin-Key` value into the Node card when needed.
The page never stores or transmits seed phrases -- proposals and votes are
signed by the SDK (`rustchain governance propose/vote`) with the caller's
Ed25519 wallet, and the page only carries the already-produced signature
hex plus the timestamp.

## Governance rules (documented client-side contract, bounty #50)

- Proposal creation requires a stake of **>= 10 RTC** (10_000_000 micro-RTC),
  enforced client-side as an integer micro-RTC comparison, never a float.
  Short stakes are rejected with a clean error mentioning "at least 10".
- **1 RTC = 1 vote**, but only **attested (active) miners** may vote; the
  node returns HTTP 403 for unattested miner ids.
- Votes are weighted by the hardware antiquity multiplier, e.g.
  **G4 = 2.5x, G5 = 3.0x** (see `ANTIQUITY_WEIGHTS` in
  `sdk/python/rustchain_sdk/governance.py`; the node's `miners.antiquity_multiplier`
  is authoritative and is returned in every vote response `weight` field and
  in proposal tallies).
- Lifecycle: **Draft -> Active (7 days) -> Passed/Failed**.
  `LIFECYCLE_DAYS = 7`, `LIFECYCLE_SECONDS = 7 * 86400`.
- Signed payloads use the server-verified canonical messages
  `propose:{miner_id}:{timestamp}` and `vote:{miner_id}:{timestamp}`
  (Ed25519), posted to `POST /api/governance/propose` and
  `POST /api/governance/vote`.
- All money is integer micro-RTC (`amounts.to_micro_rtc`), never float.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/governance/propose` | Create proposal (signed) |
| GET | `/api/governance/proposals` | List proposals (tally summary) |
| GET | `/api/governance/proposal/<id>` | Proposal detail + vote tally (weights) |
| POST | `/api/governance/vote` | Cast signed vote |
| GET | `/api/governance/results/<id>` | Final results |

## SDK + CLI

`sdk/python/rustchain_sdk/governance.py` (`GovernanceManager`):

- `propose(stake_rtc, title, body, category, *, parameter_key=None,
  parameter_value=None, timestamp=None, admin_key=None)` -- signed propose
  with the 10-RTC client-side floor.
- `list_proposals(status=None, admin_key=None)`
- `get_proposal(proposal_id, admin_key=None, votes_limit=500)` -- tally
  includes the per-vote antiquity `weight`.
- `get_results(proposal_id, admin_key=None)`
- `vote(proposal_id, vote, wallet=None, timestamp=None, admin_key=None)`
  -- yes/no/abstain map to the server's for/against/abstain.

CLI: `rustchain governance propose|list|vote|show [--json]`.