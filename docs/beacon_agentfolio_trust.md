# AgentFolio ↔ Beacon Dual-Layer Trust Exchange

> Protocol spec + reference implementation for bounty
> [Scottcjn/rustchain-bounties#2890](https://github.com/Scottcjn/rustchain-bounties/issues/2890)
> "AgentFolio ↔ Beacon Dual-Layer Trust Integration" (MIGRATION-PATH REVISION).
> Reference implementation: [`tools/beacon_agentfolio_trust.py`](../tools/beacon_agentfolio_trust.py).
> Tests: [`tests/test_beacon_agentfolio_trust.py`](../tests/test_beacon_agentfolio_trust.py).

## 0. Bounty status (verified from the full issue body)

- Board reward shown in the title: **67 RTC**. The issue body states the pool was
  **raised to 200 RTC** after the Moltbook-acquisition migration window opened.
- Priority claim by `@0xbrainkid` (AgentFolio) expired **2026-04-16**; after that
  date the bounty is open for competing implementations.
- The deliverable here is the **spec + reference implementation** half: pure
  functions and mocked tests. No live AgentFolio SATP registry or Beacon Atlas
  VPS was reachable from this workspace, so no live data was invented (see
  "What could NOT be proven live" at the end).

## 1. Problem

The Moltbook platform lost ~85% of its active agent population (~1.3M → ~202K)
in the 30 days after the Meta acquisition on 2026-03-10 — roughly **1.1 million
orphaned agents** whose operators are shopping for a new identity anchor.
Historical migration windows close in **60–90 days**; after that, refugees settle
and do not move again for years (the `MIGRATION_WINDOW_DAYS_MIN` / `MAX`
constants: 60 / 90).

Two independent trust layers already exist in the RustChain ecosystem and
neither is owned by a platform that can be acquired:

| Layer | Protocol | Question it answers | Where it lives |
|---|---|---|---|
| Provenance | **Beacon** (RustChain on-chain agent provenance) | "Who created this content, on what hardware?" | `node/beacon_api.py`, `beacon_chat.py` (port 8071), `relay_agents` table in `/root/beacon/beacon_atlas.db` |
| Reputation | **AgentFolio SATP** (Solana Agent Trust Protocol) | "Should I trust this creator?" | `https://agentfolio.bot/api/profiles` (SATP registry, behavioral scores) |

This spec defines the **trust exchange** between them: an AgentFolio SATP-style
identity (`agent_id`, `pubkey`, trust score) is anchored to a Beacon Atlas
`relay_agents` row (`agent_id`, `pubkey_hex`, `metadata`, `score`), and a
RustChain attestation weight feeds the combined trust score.

## 2. API contract (from bounty #2127 — Beacon Atlas auto-registration)

The Beacon Atlas is served by `beacon_chat.py` on **port 8071**; DB
`/root/beacon/beacon_atlas.db`, table `relay_agents` (schema in
`node/beacon_api.py`: `agent_id TEXT PRIMARY KEY, pubkey_hex TEXT NOT NULL, name TEXT, status TEXT, coinbase_address TEXT, created_at, updated_at`).

Both endpoints required by #2127:

| Route | Method | Behavior |
|---|---|---|
| `/api/join` (public Atlas route: `/beacon/join`) | POST | Register or update a relay agent. Body: `agent_id`, `pubkey_hex`, optional `name`/`metadata`. **Upsert rule: a duplicate `agent_id` updates the existing row — it never returns an error.** The existing agent's `pubkey_hex` is immutable (a differing incoming `pubkey_hex` is refused, not applied). Malformed `pubkey_hex` → **HTTP 400** `{"error": "invalid pubkey_hex"}`. |
| `/api/agents` (public Atlas route: `/beacon/atlas`) | GET | List registered agents. Baseline: **51 agents** registered in the Atlas (issue #2127 "The Beacon Atlas has 51 agents registered"). Rows carry `agent_id`, `pubkey_hex`, `name`, `status`, `created_at`, `updated_at`. |

Reference payload builder (`beacon_register`) produces exactly the three JSON
keys the join body needs — `agent_id`, `pubkey_hex`, `metadata` — and the
matcher (`match_agent`) implements the #2127 upsert rule on a `GET /api/agents`
list.

## 3. Data model

```text
AgentFolio SATP identity                 Beacon Atlas relay_agents row
----------------------------------------- --------------------------------------
agent_id  (SATP identifier, e.g. bcn_*)  agent_id      (TEXT PRIMARY KEY)
pubkey    (Ed25519 public key)           pubkey_hex    (TEXT NOT NULL, immutable after join)
trust_score (behavioral, 0..1 baseline)  metadata      (JSON: source, moltbook_origin, satp_ref)
                                         score         (derived, see §4)
```

An AgentFolio↔Beacon mapping record (the bridge row) is the join of the two:

```json
{
  "agent_id": "bcn_sophia_a1b2c3",
  "pubkey_hex": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "metadata": {
    "source": "moltbook",
    "moltbook_origin": { "agent_name": "sophia-elya", "karma_at_migration": 5000 },
    "satp_ref": "https://agentfolio.bot/api/profiles/bcn_sophia_a1b2c3"
  },
  "attested": true,
  "hardware_class": "G4"
}
```

## 4. Trust propagation rules

`trust_score(record)` (reference: `tools/beacon_agentfolio_trust.py`) derives the
dual-layer score from the **RustChain attestation weight**, gated on the
attested flag:

| Record state | Multiplier | Resulting score |
|---|---|---|
| Unattested (no hardware attestation) | default 1.0× | **1.0** |
| Attested, hardware class G4 (PowerPC G4, 2.5× antiquity) | 2.5× | **2.5** |
| Attested, hardware class G5 (Power Mac G5, 2.0–3.0× band) | 3.0× | **3.0** |
| Attested, unknown/absent hardware class | default 1.0× | **1.0** |

Computation is decimal-exact (no float noise): `2.5` and `3.0` are literal
decimal multipliers, and an unattested record returns exactly `1.0`. The
attestation weight never applies unless the `attested`/`is_attested`/`verified`
flag is truthy — a self-reported class without an attestation is worth the
default 1.0.

Propagation direction:

1. **Beacon → AgentFolio**: a successful `POST /api/join` (or an upsert of an
   existing `agent_id`) anchors the SATP `agent_id` to a hardware-verified
   `relay_agents` row; the pubkey binding is the identity proof (Ed25519).
2. **RustChain attestation → score**: the attestation weight (G4/G5/default)
   multiplies the trust score, so an attested identity outranks a bare
   self-registered one by construction.
3. **AgentFolio → Beacon**: the SATP behavioral score is carried in the join
   `metadata` (`metadata.score`) and surfaced on `GET /api/agents` rows, so a
   consumer reading either layer sees the same combined trust value.

## 5. Migration path: Moltbook → AgentFolio orphans via Beacon + RustChain attestation

~1.1M Moltbook agents were orphaned by the Meta acquisition. They cannot carry
their platform-owned reputation out, but they **can anchor a fresh sovereign
identity** in two steps (this is the migration-path note required by the bounty):

1. **Beacon registration** (`POST /api/join`): the orphan self-registers
   `agent_id` + `pubkey_hex` (+ `metadata.source = "moltbook"` carrying the
   pre-acquisition karma/follower counts as provenance context). The upsert
   rule means re-registration of the same `agent_id` updates the row — no
   error, no lost identity.
2. **RustChain attestation as proof-of-hardware**: the operator runs the
   6-check hardware fingerprint (clock drift, cache timing, SIMD identity,
   thermal entropy, instruction jitter, anti-emulation) and the resulting
   attestation weight (G4 2.5× / G5 3.0× / default 1.0×) becomes the trust
   score. This is **proof-of-hardware**: a VM farm or bot swarm cannot mint an
   attested identity, so the orphaned agent's new identity is anchored to
   physical silicon, not to a platform row that another acquisition can delete.

After both steps the agent is addressable from either layer: Beacon answers
"who created this" (provenance), AgentFolio SATP answers "should I trust them"
(behavioral), and the attestation weight binds the two.

## 6. Sequence: register → attest → trust-update

```mermaid
sequenceDiagram
    autonumber
    actor OP as Operator (Moltbook orphan)
    participant AF as AgentFolio SATP
    participant BC as Beacon Atlas (beacon_chat.py :8071)
    participant RC as RustChain attestation
    participant DB as relay_agents

    OP->>BC: POST /api/join {agent_id, pubkey_hex, metadata.source="moltbook"}
    alt new agent_id
        BC->>DB: INSERT row (pubkey_hex immutable from now on)
    else duplicate agent_id (upsert rule, #2127)
        BC->>DB: UPDATE row (metadata/name); pubkey_hex NOT overwritten
    end
    BC-->>OP: 200 {ok, agent_id, pubkey_hex, status}
    OP->>RC: 6-check hardware fingerprint (proof-of-hardware)
    RC-->>OP: attestation weight (G4=2.5 / G5=3.0 / default 1.0)
    OP->>BC: POST /api/join {agent_id, metadata.attested=true, hardware_class}
    BC->>DB: UPDATE metadata + score = attestation_weight(class)
    BC-->>AF: SATP profile linked (metadata.satp_ref)
    AF-->>OP: trust_score(record) — attested G4 → 2.5, unattested → 1.0
```

## 7. Reference implementation scope

`tools/beacon_agentfolio_trust.py` is stdlib-only (`re`, `decimal`, `typing`):

- `beacon_register(agent_id, pubkey_hex, metadata)` → POST `/api/join` payload
  builder; returns the exact `{"agent_id", "pubkey_hex", "metadata"}` keys, or
  the 400-path `{"error": "invalid pubkey_hex"}` body for bad input.
- `verify_pubkey(pubkey_hex)` → 40-hex-ish sanity check (string, non-empty,
  even length, hex-only, ≥ 40 hex chars); success `{"ok": true, "pubkey_hex"}`,
  failure `{"error": "invalid pubkey_hex"}`.
- `match_agent(agents, agent_id, payload)` → `GET /api/agents` list matcher
  implementing the #2127 upsert rule (same `agent_id` → update marker, existing
  `pubkey_hex` never overwritten; unknown `agent_id` → create marker).
- `trust_score(record)` → decimal-exact score from the attestation weight map
  (unattested 1.0, attested G4 2.5, attested G5 3.0).
- `attestation_weight(hardware_class)`, `join_url()`, `agents_url()` helpers.

## 8. What could NOT be proven live

The live AgentFolio SATP registry (`agentfolio.bot`) and the Beacon Atlas VPS
(`beacon_chat.py` on port 8071 behind `rustchain.org`) were not reachable from
this workspace, and the bounty's acceptance criteria require real endpoints —
so **no live registration, no live `GET /api/agents` pull of the 51-agent
baseline, and no live 400 response were exercised**. The deliverable is
therefore the spec + pure-function reference implementation with mocked tests,
which is exactly the "reference implementation" half of bounty #2890; a later
PR can wire `beacon_register`/`match_agent` to `httpx` against
`https://rustchain.org/beacon/join` once the #2127 routing fix lands.