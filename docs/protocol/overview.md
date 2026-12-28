# RustChain Protocol Overview

RustChain is a **DePIN** (Decentralized Physical Infrastructure Network) Layer-1
whose consensus rewards operators for keeping *real, physical* hardware alive.
Instead of rewarding hash power (Proof-of-Work) or wealth (Proof-of-Stake),
RustChain rewards **antiquity**: verified vintage and legacy silicon earns a
higher share of each epoch's reward pool. The mechanism is called
**Proof-of-Antiquity (PoA)** and is specified in **RIP-200**.

This document is the entry point for the protocol documentation set. It
describes the consensus model, the network roles, the epoch lifecycle, how
antiquity multipliers reward vintage hardware, the anti-VM fingerprint checks,
and the RTC supply and economics. Where a summary and an implementation
contract differ, prefer the node code and the canonical references linked
below.

> **Status.** Explanatory documentation. Live node responses and the
> implementation remain authoritative. Figures here are versioned project
> facts; check the live `/epoch` and `/network/info` endpoints before making
> economic claims.

## Reading set

| File | Contents |
| --- | --- |
| [Overview](./overview.md) | This file: consensus, roles, epochs, multipliers, anti-VM, RTC supply |
| [Attestation flow](./attestation-flow.md) | What miners send, what nodes validate, nonce/replay handling, sequence diagram |
| [Epoch settlement](./epoch-settlement.md) | Reward calculation and distribution, flow diagram |
| [API reference](./api-reference.md) | Every public endpoint with curl examples |
| [Glossary](./glossary.md) | RIP-200, PoA, antiquity, epoch, attestation, RTC, micro-RTC, and more |
| [Protocol diagrams](./diagrams.md) | Existing consensus/attestation and settlement diagrams |
| [Canonical protocol spec](../PROTOCOL.md) | RIP-200 scope, trust model, security, API orientation |
| [Hardware fingerprinting](../hardware-fingerprinting.md) | The six behavioral checks in depth |
| [Token economics](../token-economics.md) | Supply, emissions, multipliers, fees |
| [Glossary (repo root)](../GLOSSARY.md) | Shared terminology and multiplier reference |

Canonical API contracts: [API.md](../API.md), [API walkthrough](../API_WALKTHROUGH.md),
[OpenAPI](../api/openapi.yaml), [read-only API contract](../READ_ONLY_API_CONTRACT.md).

## 1. RIP-200 Proof-of-Antiquity consensus

RIP-200 is RustChain's **Proof-of-Attestation / Proof-of-Antiquity** consensus.
The short version:

- **1 CPU = 1 vote.** Each unique hardware device gets one consensus
  participation slot per epoch. There is no advantage from faster CPUs or from
  running multiple threads.
- **Rewards are weighted by antiquity.** After a device is enrolled, its share
  of the epoch pot is scaled by its hardware antiquity multiplier (a G4 earns
  more per slot than a modern x86_64 box).
- **No hash puzzles.** Miners do not solve PoW puzzles. They submit hardware
  attestations; the node validates the fingerprint and enrolls the device for
  the epoch. This is attestation, not hashing.
- **Round-robin attestation.** Eligibility and ordering are round-robin across
  enrolled devices; the implementation is in the node's RIP-200 reward module
  (`node/rewards_implementation_rip200.py`) and the PoA spec at
  `specs/RIP_POA_SPEC_v1.0.md`.

RustChain is written in **Python** (Flask + SQLite); the "Rust" in the name
refers to the token (RTC = RustChain Token) and to iron oxide on vintage
iron-containing components, not to the implementation language.

### Trust model

- Hardware evidence is **anti-emulation input, not an absolute physical
  guarantee**. The node combines multiple signals; a failed check is
  interpreted under the node's current policy.
- Attestation writes are authenticated/validated enrollment inputs. An
  attestation report is not a credential and is not proof by itself.
- Settlement is an epoch-scoped accounting operation. The reward formula is
  proportional to eligible weight.

### RIP numbering

RustChain uses **RIP** (RustChain Improvement Proposal) numbering for protocol
and economic changes, mirrored in the [`rips/`](../../rips/docs) tree:

| RIP | Subject |
| --- | --- |
| RIP-0001 | Proof-of-Antiquity foundation ([`rips/docs/RIP-0001-proof-of-antiquity.md`](../../rips/docs/RIP-0001-proof-of-antiquity.md)) |
| RIP-0004 | Supply and allocation rules (fixed 2^23 cap) |
| RIP-0007 | Entropy fingerprinting ([`rips/docs/RIP-0007-entropy-fingerprinting.md`](../../rips/docs/RIP-0007-entropy-fingerprinting.md)) |
| RIP-0201 | Fleet immune system ([`rips/docs/RIP-0201-fleet-immune-system.md`](../../rips/docs/RIP-0201-fleet-immune-system.md)) |
| RIP-0310 | Proof of Provenance — binds agent identity + verified hardware to published content |
| RIP-200 | Proof-of-Attestation consensus (1 CPU = 1 Vote) — this document's subject |
| RIP-302 | Agent economy ([`rips/docs/RIP-302-agent-economy.md`](../../rips/docs/RIP-302-agent-economy.md)) |

Everyday changes land through pull requests; protocol and economic changes
(consensus, attestation rules, reward weights, token supply) go through a RIP
discussed in public. Supply and allocation rules from RIP-0004 change only
through a new RIP. See [GOVERNANCE.md](../../GOVERNANCE.md).

## 2. Network roles

| Role | What it does | Where it is documented |
| --- | --- | --- |
| **Node** (attestation node) | Validates fingerprints, enrolls miners per epoch, runs settlement, anchors to Ergo. Holds the SQLite ledger. | [Attestation flow](./attestation-flow.md), [API reference](./api-reference.md) |
| **Miner** | Runs on a physical machine, collects the 6+1 hardware checks, builds a fingerprint, signs it with Ed25519, and submits to a node every slot. | [Attestation flow](./attestation-flow.md), [hardware fingerprinting](../hardware-fingerprinting.md) |
| **Attestation node** | The server-side role that cross-validates SIMD features against claimed architecture, runs ROM clustering, analyzes timing distributions, and flags thermal anomalies. | [Attestation flow](./attestation-flow.md) |

The live network has attestation nodes at `50.28.86.131` (primary, Louisiana),
`50.28.86.153` (secondary + BoTTube), and a lab IBM POWER8 S824 (ppc64le,
512GB RAM) as the first non-x86 node. Two volunteer nodes (US Proxmox, Hong
Kong CognetCloud) have come and gone. The node base URL used in examples is
`https://50.28.86.131`.

A **wallet** has two identities: a readable `miner_id` used for mining rewards
and balance checks, and an `RTC...` Ed25519 address used for signed transfers.
See [wallet setup](../WALLET_SETUP.md).

## 3. Epoch lifecycle

An **epoch** is the discrete window over which attestations are batched,
validated, and finalized into ledger state.

| Parameter | Value |
| --- | --- |
| Block time | 600 s (10 min) |
| Slots per epoch | 144 |
| Epoch duration | ~24 h |
| Epoch pot | 1.5 RTC (fixed, no halving) |
| Settlement delay | ~5 min (Ergo anchoring) |

Lifecycle per epoch:

1. **Enrollment.** A miner submits a signed attestation (`POST
   /attestation/submit`). The node verifies the signature, runs the 6+1
   fingerprint checks, rejects VMs/emulators, and rejects duplicate hardware
   already bound to another wallet. On success the device is enrolled for the
   current epoch with its antiquity multiplier.
2. **Per-slot attestation.** Miners keep attesting roughly every 10 minutes
   (each slot). A device that stops attesting for ~20 minutes is treated as
   inactive and excluded from settlement.
3. **Epoch close.** At slot 144 the node collects enrolled miners, filters to
   those active in the last 20 minutes, and computes total antiquity weight.
4. **Reward distribution.** Each miner's reward is
   `epoch_pot × (multiplier / total_weight)`, normalized so the distributed
   total equals the pot. The full formula and edge cases (empty epoch rollover,
   single miner, inactive exclusion) are in [epoch settlement](./epoch-settlement.md).
5. **Ergo anchoring.** The settlement hash (SHA-256 over the canonical
   settlement JSON) is written to an Ergo private chain box register (R4-R9)
   for external immutability and timestamping. See
   [BCOS.md](../../BCOS.md) for the certification/anchoring layer.
6. **Wallet credit + next epoch.** Balances are credited; the epoch counter
   increments and the next window opens.

The settlement sequence is diagrammed in [epoch settlement](./epoch-settlement.md)
and in the existing [protocol diagrams](./diagrams.md).

## 4. Antiquity multipliers — vintage hardware is rewarded

Antiquity multipliers scale a device's reward share. Older, rarer silicon gets
a higher multiplier; modern commodity hardware is deliberately below par; cheap
farmable ARM NAS/SBC boxes are penalized. This is the "hardware appreciates in
value as it ages" thesis.

| Hardware | Multiplier | Era | Why it matters |
| --- | --- | --- | --- |
| Acorn ARM2 (1987) | 4.0x | MYTHIC | Where ARM began |
| DEC VAX-11/780 (1977) | 3.5x | MYTHIC | "Shall we play a game?" |
| Inmos Transputer (1984) | 3.5x | MYTHIC | Parallel computing pioneer |
| Motorola 68000 (1979) | 3.0x | LEGENDARY | Amiga, Atari ST, classic Mac |
| Sun SPARC (1987) | 2.9x | LEGENDARY | Workstation royalty |
| SGI MIPS R4000 (1991) | 2.7x | LEGENDARY | 64-bit before it was cool |
| PowerPC G4 (2003) | 2.5x | ANCIENT | Still running, still earning |
| PS3 Cell BE (2006) | 2.2x | ANCIENT | 7 SPE cores of legend |
| PowerPC G5 | 2.0x | ANCIENT | |
| RISC-V (2014) | 1.4x | EXOTIC | Open ISA, the future |
| Apple Silicon M1 (2020) | 1.2x | MODERN | Efficient, welcome |
| Modern x86_64 | 0.8x | MODERN | Below par on purpose — for now |
| Modern ARM NAS/SBC | 0.0005x | PENALTY | Cheap, farmable, penalized |

A worked example (8 miners sharing a 1.5 RTC pot):

```
G4 Mac (2.5x):     0.30 RTC
G5 Mac (2.0x):     0.24 RTC
Modern PC (1.0x):  0.12 RTC
```

The exact per-epoch formula and normalization are in
[epoch settlement](./epoch-settlement.md). The full multiplier reference is in
[token economics](../token-economics.md) and the repo-root [GLOSSARY.md](../GLOSSARY.md).

## 5. Anti-VM: the 6+1 fingerprint checks

Every candidate device must pass the hardware fingerprint pipeline before it
can enroll. A VM farm or emulator pretending to be a G4 fails. The six
behavioral checks plus the temporal-consistency check (+1):

| # | Check | Physical principle | Why VMs fail |
| --- | --- | --- | --- |
| 1 | Clock-skew & oscillator drift | Nanosecond crystal-oscillator variance that compounds with silicon age | Virtual clocks are too perfect / deterministic |
| 2 | Cache timing fingerprint | L1/L2/L3 access-latency hierarchy (ratio ~2.5-4.0) | Flat or shared host cache hierarchy |
| 3 | SIMD unit identity | AltiVec / SSE / NEON microarchitectural execution bias | Emulated or mismatched SIMD flags vs claimed arch |
| 4 | Thermal drift entropy | Heat curves unique to real packaging, heatsink, ambient | Uniform, synthetic thermal response |
| 5 | Instruction path jitter | Cycle-level variance from branch predictor / cache / TLB state | Constant synthetic cycle deltas |
| 6 | Anti-emulation detection | Active probes for SheepShaver, QEMU, Docker, LXC, K8s; CPUID/MMU checks | Known hypervisor signatures |
| +1 | Temporal consistency | Historical drift/CV bands over recent snapshots; frozen profiles (zero variance) are rejected | Frozen or randomized-spoofed history |

Server-side, the attestation node does **not** trust self-reported data. It
cross-validates SIMD features against the claimed architecture, detects **ROM
clustering** (multiple "different" machines with identical ROM hashes = an
emulator farm), analyzes timing distributions (real oscillators have
imperfections; synthetic ones are too perfect), and flags thermal anomalies.

Enforcement: detected VMs/emulators receive **one billionth** of normal
rewards — effectively zero. Real hardware only.

Full check-by-check detail: [hardware fingerprinting](../hardware-fingerprinting.md)
and the research notes in [`docs/attestation_fuzzing.md`](../attestation_fuzzing.md).

## 6. RTC supply and economics

| Parameter | Value |
| --- | --- |
| Total supply | **8,388,608 RTC** (2^23 — pure binary). Fixed forever, consensus-enforced cap |
| Block reward | 1.5 RTC per epoch (fixed, no halving) |
| Block time | 600 s |
| Epoch | 144 blocks (~24 h) |
| Emission | Fixed 1.5 RTC/epoch until the 2^23 cap is reached (per RIP-0004 and the running node) |

### Supply distribution

| Zone | Allocation | RTC | Purpose |
| --- | --- | --- | --- |
| Block mining | 94% | 7,885,292 | PoA validator rewards, paid to real vintage hardware |
| Founders | 1.5% | 125,829 | `founder_founders` |
| Dev fund | 1.5% | 125,829 | `founder_dev_fund` |
| Team / bounty | 1.5% | 125,829 | `founder_team_bounty` — contributor bounties |
| Community | 1.5% | 125,829 | `founder_community` — airdrops, grants |

Total premine is **6%** (503,316 RTC = 4 × 125,829.12, one per founder
wallet). Premine wallets carry a 1-year on-chain unlock delay. No VC pre-sale,
no private allocation. Early miners were `pawnshop_g4_115` and `dual-g4-125`.

### Fees

| Operation | Fee |
| --- | --- |
| Attestation | Free |
| Transfer | 0.0001 RTC |
| Withdrawal to Ergo | 0.001 RTC + Ergo tx fee |

### Reference-rate note (the honest version)

RTC is an **experimental in-ecosystem token with no cash value and no
off-ramp**. The internal reference rate (1 RTC = $0.15 at ~1,000 wallet
holders, scaling with holder count) is an **accounting unit for bounties and
service credits — not a market price**. RTC is **one way in, no way out**: it
is earned for contributions, or bought as credits on BoTTube to spend on
services inside the ecosystem. There is no redemption and no cash-out. The wRTC
bridge is disabled. Treat any dollar figure as bookkeeping, never as a promise
of value. Full detail: [token economics](../token-economics.md) and
[WHAT_IF_RTC_FUNDAMENTALS.md](../WHAT_IF_RTC_FUNDAMENTALS.md) (*analysis, not a
promise*).

### Micro-RTC ledger rule

The node stores balances as integer **micro-RTC** with `ACCOUNT_UNIT = 1_000_000`
(one RTC = 1,000,000 micro-RTC). The Python SDK enforces the same rule in
[`sdk/python/rustchain_sdk/amounts.py`](../../sdk/python/rustchain_sdk/amounts.py):
amounts are quantized down to 6 decimal places, and anything finer than one
micro-RTC is rejected rather than silently dropped. The smallest representable
unit is `0.000001` RTC.

## 7. Ergo anchoring and BCOS

Blocks and epoch settlements are anchored to an **Ergo private chain** via
register-based commitments (settlement hash in box register R4, label in R5,
timestamp in R6). This gives external immutability and a timestamp without
exposing the full RustChain ledger. The certification/verification layer is
described in [BCOS.md](../../BCOS.md) (blockchain-certified open source, 44
certs issued). RIP-0310 (Proof of Provenance) extends hardware-verified
identity to published content.

## 8. Where to go next

- New to the network: [quickstart](../QUICKSTART.md), [beginner guide](../MINING_GUIDE.md)
- Running a node: [node operator guide](../NODE_OPERATOR_GUIDE.md)
- The canonical API: [API.md](../API.md) and [API walkthrough](../API_WALKTHROUGH.md)
- Deep dive on checks: [hardware fingerprinting](../hardware-fingerprinting.md)
- Economics: [token economics](../token-economics.md)
- This set's companion files: [attestation flow](./attestation-flow.md),
  [epoch settlement](./epoch-settlement.md), [API reference](./api-reference.md),
  [glossary](./glossary.md)