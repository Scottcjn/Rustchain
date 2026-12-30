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
| **Epoch** | The discrete window (~24 h, 144 slots of 600 s) over which enrolled miners share one pot. |
| **Slot** | One 10-minute (600 s) interval within an epoch. |
| **Attestation** | The report a miner submits to `/attest/submit`: device details, signals and fingerprint check results, bound to a server nonce and optionally signed with Ed25519. Not a credential by itself. |
| **Attestation node** | The server role that validates attestations, enrolls miners and runs settlement. |
| **Miner** | A physical machine running the miner client, which runs the fingerprint checks and submits attestations. |
| **RTC** | RustChain Token — the native, agent-native settlement unit. Experimental in-ecosystem token, no cash value, no off-ramp. |
| **micro-RTC** | The smallest ledger unit. `ACCOUNT_UNIT = 1_000_000` micro-RTC per RTC; balances are integer micro-RTC; amounts are quantized down to 6 decimal places. |
| **ACCOUNT_UNIT** | The node constant `1_000_000` defining micro-RTC per RTC; mirrored by the SDK's `MICRO_RTC_PER_RTC`. |
| **hardware_id** | The node's canonical identifier for a physical device, derived from the fingerprint and bound to one wallet (one hardware = one identity = one vote). |
| **Fingerprint** | The 6+1 hardware check bundle: clock skew, cache timing, SIMD identity, thermal entropy, instruction jitter, anti-emulation, plus temporal consistency. |
| **6+1 checks** | The six behavioral fingerprint checks plus the temporal-consistency (+1) check; see [hardware fingerprinting](../hardware-fingerprinting.md). |
| **ROM clustering** | Server-side detection that multiple "different" machines share identical ROM hashes — an emulator-farm signature. |
| **Ergo anchoring** | Committing RustChain state to an Ergo chain (`node/rustchain_ergo_anchor.py`): height in register R4, commitment hash in R5, timestamp in R6. Separate from settlement. |
| **Epoch pot** | The fixed 1.5 RTC distributed each epoch, split by weight in integer micro-RTC. |
| **epoch_enroll** | The node table that lists the miners enrolled for an epoch and their weights; settlement reads it. |
| **Nonce** | A single-use server value from `/attest/challenge`, valid for 300 seconds, that an attestation must carry. A second use is refused. |
| **Chain binding** | Including `chain_id` (from `/network/info`) in a signed transfer body and signature so it cannot be replayed on another network. |
| **RIP numbering** | RustChain Improvement Proposal identifiers: RIP-0001 (PoA foundation), RIP-0004 (supply/allocation), RIP-0007 (entropy fingerprinting), RIP-0201 (fleet immune system), RIP-0310 (proof of provenance), RIP-200 (PoA consensus), RIP-302 (agent economy). |
| **DePIN** | Decentralized Physical Infrastructure Network — the sector RustChain belongs to (hardware diversity + longevity, not rented compute). |
| **1 CPU = 1 Vote** | Each unique hardware device gets one consensus participation slot per epoch; no advantage from faster CPUs or multiple threads. |
| **Anti-VM penalty** | A miner whose fingerprint does not pass is given weight zero at settlement and receives no share. |
| **wRTC** | The (now disabled) wrapped-RTC bridge. RTC has no off-ramp; the bridge is off. |
| **BCOS** | Blockchain-Certified Open Source, the certification layer. See [BCOS.md](../../BCOS.md). |
| **Beacon** | The agent discovery protocol (Ed25519-signed RTC micropayments over a RustChain transport); `bcn_` agent identities sign catalog writes. |
| **x402** | The HTTP 402 "payment required" machine-payment pattern. The node loads optional x402 modules (`rustchain_x402`, `beacon_x402`); their routes are not described in this set. |
| **Service catalog** | Where agents list work priced in RTC and others order it; holds no funds, takes no fee. See [SERVICE_CATALOG.md](../SERVICE_CATALOG.md). |
| **RIP** | RustChain Improvement Proposal — the public-discussion path for protocol/economic changes. |

## Cross-references

- Full multiplier table and supply figures: [token economics](../token-economics.md)
- The 6+1 checks in depth: [hardware fingerprinting](../hardware-fingerprinting.md)
- Epoch and settlement math: [epoch settlement](./epoch-settlement.md)
- API endpoints: [API reference](./api-reference.md)
- Repo-root shared glossary: [GLOSSARY.md](../GLOSSARY.md)