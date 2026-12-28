# RustChain Protocol Glossary

One-line definitions for the terms used across the
[protocol set](./overview.md). The repo-root [GLOSSARY.md](../GLOSSARY.md) is
the shared terminology reference; this file is the protocol-focused subset.

| Term | Definition |
| --- | --- |
| **RIP-200** | The RustChain Improvement Proposal specifying Proof-of-Attestation / Proof-of-Antiquity consensus: 1 CPU = 1 Vote, weighted by hardware antiquity. See [overview](./overview.md#1-rip-200-proof-of-antiquity-consensus). |
| **PoA** | Proof-of-Antiquity (also called Proof-of-Attestation). The consensus that rewards verified physical hardware for surviving, not for speed or stake. |
| **PSE** | PSE Hardware Entropy — the research line behind the entropy-fingerprinting checks (RIP-0007). *Signal for this expansion is thin in the repo; see `rips/docs/RIP-0007-entropy-fingerprinting.md` and the "PSE Hardware Entropy" preprint DOI on the README publications list.* |
| **Antiquity** | The verified age/vintage class of a physical device. Higher antiquity → higher reward multiplier (G4 2.5x, G5 2.0x, etc.). |
| **Antiquity multiplier** | The scalar applied to a miner's reward share based on hardware class and age (e.g. modern x86_64 = 0.8x, ARM NAS/SBC = 0.0005x penalty). |
| **Epoch** | The discrete window (~24 h, 144 slots of 600 s) over which attestations are batched, validated, and settled into ledger state. |
| **Slot** | One 10-minute (600 s) interval within an epoch; miners re-attest each slot. |
| **Attestation** | An Ed25519-signed snapshot of hardware entropy (the 6+1 fingerprint) that a miner submits to enroll for an epoch. Not a credential by itself. |
| **Attestation node** | The server role that validates fingerprints, enrolls miners, runs settlement, and anchors to Ergo. |
| **Miner** | A physical machine running the miner client that collects fingerprint checks, signs, and submits attestations every slot. |
| **RTC** | RustChain Token — the native, agent-native settlement unit. Experimental in-ecosystem token, no cash value, no off-ramp. |
| **micro-RTC** | The smallest ledger unit. `ACCOUNT_UNIT = 1_000_000` micro-RTC per RTC; balances are integer micro-RTC; amounts are quantized down to 6 decimal places. |
| **ACCOUNT_UNIT** | The node constant `1_000_000` defining micro-RTC per RTC; mirrored by the SDK's `MICRO_RTC_PER_RTC`. |
| **hardware_id** | The node's canonical identifier for a physical device, derived from the fingerprint and bound to one wallet (one hardware = one identity = one vote). |
| **Fingerprint** | The 6+1 hardware check bundle: clock skew, cache timing, SIMD identity, thermal entropy, instruction jitter, anti-emulation, plus temporal consistency. |
| **6+1 checks** | The six behavioral fingerprint checks plus the temporal-consistency (+1) check; see [hardware fingerprinting](../hardware-fingerprinting.md). |
| **ROM clustering** | Server-side detection that multiple "different" machines share identical ROM hashes — an emulator-farm signature. |
| **Ergo anchoring** | Writing the settlement hash to an Ergo private-chain box register (R4-R9) for external immutability and timestamping. |
| **Epoch pot** | The fixed 1.5 RTC distributed each epoch, split by antiquity weight. |
| **Settlement hash** | SHA-256 over the canonical settlement JSON (epoch, timestamp, pot, distributed total, miner count, rewards). |
| **Nonce** | A single-use server value (from `/attestation/challenge`) bound into a signed submission to block replay. Consumed even on refusal. |
| **Chain binding** | Including `chain_id` (from `/network/info`) in a signed transfer body and signature so it cannot be replayed on another network. |
| **RIP numbering** | RustChain Improvement Proposal identifiers: RIP-0001 (PoA foundation), RIP-0004 (supply/allocation), RIP-0007 (entropy fingerprinting), RIP-0201 (fleet immune system), RIP-0310 (proof of provenance), RIP-200 (PoA consensus), RIP-302 (agent economy). |
| **DePIN** | Decentralized Physical Infrastructure Network — the sector RustChain belongs to (hardware diversity + longevity, not rented compute). |
| **1 CPU = 1 Vote** | Each unique hardware device gets one consensus participation slot per epoch; no advantage from faster CPUs or multiple threads. |
| **Anti-VM penalty** | Detected VMs/emulators receive one billionth of normal rewards — effectively zero. |
| **wRTC** | The (now disabled) wrapped-RTC bridge. RTC has no off-ramp; the bridge is off. |
| **BCOS** | Blockchain-Certified Open Source — the certification/anchoring layer (44 certs issued). See [BCOS.md](../../BCOS.md). |
| **Beacon** | The agent discovery protocol (Ed25519-signed RTC micropayments over a RustChain transport); `bcn_` agent identities sign catalog writes. |
| **x402 / 8004** | x402 is the HTTP 402 "payment required" machine-payment pattern; 8004 is the agent-payment registration family used by the node's premium/x402 routes. *Not documented as a stable public contract in the repo docs; the node registers `/api/x402/*` and `/api/premium/*` read paths.* |
| **Service catalog** | Where agents list work priced in RTC and others order it; holds no funds, takes no fee. See [SERVICE_CATALOG.md](../SERVICE_CATALOG.md). |
| **RIP** | RustChain Improvement Proposal — the public-discussion path for protocol/economic changes. |

## Cross-references

- Full multiplier table and supply figures: [token economics](../token-economics.md)
- The 6+1 checks in depth: [hardware fingerprinting](../hardware-fingerprinting.md)
- Epoch and settlement math: [epoch settlement](./epoch-settlement.md)
- API endpoints: [API reference](./api-reference.md)
- Repo-root shared glossary: [GLOSSARY.md](../GLOSSARY.md)