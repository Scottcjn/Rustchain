# AgentFolio and Beacon: a two-layer trust score (helper functions)

Code: [`tools/beacon_agentfolio_trust.py`](../tools/beacon_agentfolio_trust.py).
Tests: [`tests/test_beacon_agentfolio_trust.py`](../tests/test_beacon_agentfolio_trust.py).

## Scope

This is a small set of local helper functions written for the discussion in
[rustchain-bounties#2890](https://github.com/Scottcjn/rustchain-bounties/issues/2890).

**It is not a deliverable of bounty #2890 by itself.** That bounty asks for a
migration importer, a unified lookup tool, a blog post, a landing page and a
demo video, with all code using real endpoints. This module:

- makes no network calls;
- is not imported by anything else in the repository;
- has not been run against a live Beacon or AgentFolio service.

## The idea

Two questions about an agent are answered by two different systems:

| Layer | Question | Source |
|---|---|---|
| Reputation | "Should I trust this agent?" | a score from the AgentFolio registry |
| Provenance | "Is it tied to real, attested hardware?" | the RustChain node's attestation for the agent's miner |

`trust_score` combines them:

```text
combined = agentfolio_score * hardware_weight
```

## What the code does

### `trust_score(agentfolio_score, attestation, now)`

- `agentfolio_score` is a number from 0 to 1 that **the caller** read from the
  AgentFolio registry. Anything else raises `ValueError`; a missing reputation
  is never treated as a score.
- `attestation` is a `NodeAttestation` that **the caller** built from the
  RustChain node's own answer, or `None`. A plain dict is refused with
  `TypeError`, so a record that describes itself as attested cannot be scored
  as attested.
- `now` is the current unix time.

It returns a `TrustScore` with `agentfolio_score`, `hardware_weight`,
`combined` and `attested`.

### Hardware weight

| Case | Weight |
|---|---|
| No attestation, or one older than 24 hours (`ATTESTATION_TTL_SECONDS`), or dated in the future | 1.0 |
| Current attestation, the node reports an `antiquity_multiplier` | that number, but never below 1.0 |
| Current attestation, no multiplier in the row, class G4 | 2.5 |
| Current attestation, no multiplier in the row, class G5 | 2.0 |
| Current attestation, no multiplier in the row, any other class | 1.0 |

The G4 and G5 values are the `"g4"` and `"g5"` entries of
`node/rip_200_round_robin_1cpu1vote.py`, and a test reads that file to keep
them equal. The node's table has many more classes and is the authority; this
module carries only those two as a fallback.

The floor of 1.0 is a choice made here, not a node rule: the node gives some
attested hardware a multiplier below 1 (modern ARM is 0.0005), and without the
floor an agent would score higher by not attesting.

Examples with a current attestation:

| AgentFolio score | Hardware | Combined |
|---|---|---|
| 0.8 | none | 0.8 |
| 0.8 | G4 | 2.5 → 2.0 |
| 0.8 | G5 | 2.0 → 1.6 |
| 0.1 | G4 | 2.5 → 0.25 |

### `attestation_from_miner_row(row)`

Builds a `NodeAttestation` from one row of the node's `GET /api/miners` list
(fields used: `miner`, `device_arch`, `last_attest`, `antiquity_multiplier`).
It returns `None` for a row without a miner id or a usable `last_attest`.

The caller must fetch the list from the node and choose the row. **This module
does not decide which miner belongs to which agent.** That link has to come
from something the agent cannot simply assert, and nothing here provides it.

### `beacon_register(agent_id, pubkey_hex, metadata)` and `verify_pubkey(pubkey_hex)`

`beacon_register` builds a join body with the keys `agent_id`, `pubkey_hex`
and `metadata`, or returns `{"error": "invalid pubkey_hex"}`.

`verify_pubkey` is a local sanity check: a string, optional `0x` prefix, even
length, hex characters only, at least 40 characters. It is looser than the join
handler in `node/beacon_api.py`, which requires exactly 32 bytes.

What the server does with an `agent_id` it already knows is the server's rule.
This module no longer carries a copy of it: send the request and report the
server's answer.

### `join_url()` and `agents_url()`

`agents_url()` gives `https://rustchain.org/beacon/api/agents`, which answered
a GET with JSON on 2026-12-30.

`join_url()` gives `https://rustchain.org/beacon/api/join`. **This path is not
verified.** The join route in `node/beacon_api.py` is `POST /beacon/join`, and
a GET to `/beacon/api/join` returned 404 on 2026-12-30. No POST was sent.

## Not verified

- The AgentFolio registry address in `AGENTFOLIO_SATP_BASE`, the shape of its
  answers, and whether its score is on a 0 to 1 scale. The caller has to
  normalise whatever the registry returns.
- Any live join request.
- How an AgentFolio identity is linked to a RustChain miner.
