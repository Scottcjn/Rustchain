# RustChain Protocol Documentation — Summary

Index for the bounty #8 protocol documentation set. Each entry links to a
document with a one-line description. The canonical entry point for this set
is also summarized in [`docs/protocol/README.md`](protocol/README.md).

## Protocol set (`docs/protocol/`)

- [Overview](protocol/overview.md) — RIP-200 Proof-of-Antiquity consensus, network roles, epoch lifecycle, antiquity multipliers, the 6+1 anti-VM checks, and RTC supply/economics.
- [Attestation flow](protocol/attestation-flow.md) — what miners send, what the node validates, nonce/replay handling, with a Mermaid sequence diagram.
- [Epoch settlement](protocol/epoch-settlement.md) — reward calculation and distribution with a Mermaid flow diagram.
- [API reference](protocol/api-reference.md) — the endpoints this set relies on (`/health`, `/epoch`, `/api/miners`, `/wallet/balance`, `/wallet/transfer/signed`, `/network/info`, `/attest/challenge`, `/attest/submit`, `/governance/*`, `/catalog/*`), with curl examples and observed responses.
- [Glossary](protocol/glossary.md) — RIP-200, PoA, PSE, antiquity, epoch, attestation, RTC, micro-RTC, hardware_id, fingerprint, x402, and RIP numbering.

## Canonical companions (repo root `docs/`)

- [Protocol specification](PROTOCOL.md) — RIP-200 scope, trust model, security, API orientation.
- [Hardware fingerprinting](hardware-fingerprinting.md) — the six behavioral checks and anti-emulation signals in depth.
- [Epoch settlement (root)](epoch-settlement.md) — the existing settlement reference this set summarizes.
- [Attestation flow (root)](attestation-flow.md) — the existing attestation reference this set summarizes.
- [API reference (root)](api-reference.md) and [API.md](API.md) — canonical API contracts.
- [API walkthrough](API_WALKTHROUGH.md) — first-steps developer integration.
- [Read-only API contract](READ_ONLY_API_CONTRACT.md) — read-path contract CI enforces.
- [Token economics](token-economics.md) — supply, emissions, multipliers, fees.
- [Tokenomics v1](tokenomics_v1.md) — versioned tokenomics facts.
- [Glossary (root)](GLOSSARY.md) — shared terminology and multiplier reference.
- [Protocol diagrams](protocol/diagrams.md) — existing consensus/attestation and settlement diagrams.
- [Service catalog](SERVICE_CATALOG.md) — RTC-priced agent work listings and orders.
- [BCOS](../BCOS.md) — blockchain-certified open source verification and Ergo anchoring.
- [Governance](../GOVERNANCE.md) — how protocol and economic changes are decided (RIPs).
- [Consensus invariant attractor](CONSENSUS_INVARIANT_ATTRACTOR.md) — deterministic settlement invariants.

## Reading order

1. [Overview](protocol/overview.md)
2. [Attestation flow](protocol/attestation-flow.md)
3. [Epoch settlement](protocol/epoch-settlement.md)
4. [API reference](protocol/api-reference.md)
5. [Glossary](protocol/glossary.md)

## Validation

From the repository root:

```bash
python tools/check_relative_links.py
python -m compatibility_lab ci
```

The first checks repository-owned relative links; the second runs the read-only
API and documentation contract checks used by CI.