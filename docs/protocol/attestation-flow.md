# RustChain Attestation Flow

Attestation is how a miner proves it runs on **authentic physical hardware**
and enrolls in the current epoch to earn RTC. This document covers what miners
send, what the node validates, and how nonces and replay protection work. It
companion to the [protocol overview](./overview.md), [epoch settlement](./epoch-settlement.md),
and the canonical [API reference](./api-reference.md).

> Attestation writes are authenticated/validated enrollment inputs. An
> attestation report is not a credential and is not proof by itself.

## 1. Sequence diagram

```mermaid
sequenceDiagram
    participant M as Miner
    participant C as Miner client
    participant N as Attestation node
    participant DB as Node database
    participant E as Ergo chain

    M->>C: Start mining session
    C->>C: Collect system info (arch, family, model, os)
    C->>C: Run 6+1 hardware fingerprint checks
    C->>C: Build fingerprint JSON
    C->>C: Sign payload with Ed25519 key
    C->>N: POST /attestation/challenge (nonce request)
    N-->>C: challenge + server nonce + policy
    C->>N: POST /attestation/submit (signed attestation + nonce)
    N->>N: Verify Ed25519 signature over canonical payload
    N->>N: Run 6+1 fingerprint checks
    N->>N: Cross-validate SIMD features vs claimed arch
    N->>DB: ROM clustering check (identical ROM hash = emulator farm)
    N->>N: Analyze timing distributions (real oscillators imperfect)
    N->>N: Flag thermal anomalies (VMs uniform)

    alt Valid attestation + unique hardware
        N->>DB: Enroll device in current epoch
        N->>DB: Record antiquity multiplier
        N-->>C: 200 {enrolled: true, multiplier: 2.5}
        C-->>M: Mining active
    else VM / emulator detected
        N-->>C: 400 {error: "VM_DETECTED"}
        C-->>M: Attestation failed (1-billionth rewards)
    else Duplicate hardware
        N-->>C: 409 {error: "HARDWARE_ALREADY_ENROLLED"}
        C-->>M: Hardware already bound to another wallet
    end

    Note over M,N: Miner re-attests every slot (~10 min)
    Note over N: Slot 144 reached — epoch close
    N->>DB: Collect enrolled miners, filter active (<20 min)
    N->>DB: Compute total antiquity weight
    N->>DB: Calculate + normalize rewards to 1.5 RTC pot
    N->>DB: Credit RTC to wallets
    N->>N: Generate settlement hash (SHA-256)
    N->>E: Anchor settlement hash (Ergo box register R4)
    E-->>N: Ergo tx id
    N->>DB: Record settlement
    N-->>M: Balance visible via GET /wallet/balance
```

## 2. What miners send

### 2.1 Attestation payload

A miner builds a JSON attestation and signs the canonical form with its
Ed25519 key:

```json
{
  "miner_id": "scott",
  "timestamp": 1770112912,
  "device_info": {
    "arch": "PowerPC",
    "family": "G4",
    "model": "PowerBook5,6",
    "os": "Mac OS X 10.5.8",
    "python_version": "2.5.1"
  },
  "fingerprint": {
    "clock_skew": {
      "drift_ppm": 12.5,
      "jitter_ns": 847,
      "oscillator_age_estimate": 24
    },
    "cache_timing": {
      "l1_latency_ns": 4,
      "l2_latency_ns": 12,
      "l3_latency_ns": null,
      "hierarchy_ratio": 3.0
    },
    "simd_identity": {
      "instruction_set": "AltiVec",
      "pipeline_bias": 0.73,
      "vector_width": 128
    },
    "thermal_entropy": {
      "idle_temp_c": 38.2,
      "load_temp_c": 67.8,
      "variance": 4.2,
      "sensor_count": 3
    },
    "instruction_jitter": {
      "mean_ns": 2.3,
      "stddev_ns": 0.8,
      "samples": 10000
    },
    "behavioral_heuristics": {
      "cpuid_clean": true,
      "mac_oui_valid": true,
      "no_hypervisor": true,
      "dmi_authentic": true
    }
  },
  "signature": "Ed25519_base64_signature_here..."
}
```

### 2.2 Field meanings

| Field | Meaning |
| --- | --- |
| `miner_id` | Readable miner wallet id (e.g. `scott`). Must match the name used at first attestation for balance queries. |
| `timestamp` | Unix epoch seconds of the attestation. |
| `device_info.arch` | CPU architecture: `PowerPC`, `x86_64`, `ARM`, `ppc64le`. |
| `device_info.family` | CPU family: `G4`, `G5`, `Pentium4`, `M1`, … |
| `device_info.model` | Hardware model identifier (e.g. `PowerBook5,6`). |
| `device_info.os` | OS version string. |
| `device_info.python_version` | Miner client runtime version. |
| `clock_skew.drift_ppm` | Crystal oscillator drift in parts-per-million. |
| `clock_skew.jitter_ns` | Nanosecond timing variance. |
| `clock_skew.oscillator_age_estimate` | Estimated years since manufacture. |
| `cache_timing.l1/l2/l3_latency_ns` | Cache access latencies; `l3` may be `null` when absent. |
| `cache_timing.hierarchy_ratio` | L2/L1 latency ratio; healthy real hardware is ~2.5-4.0. |
| `simd_identity.instruction_set` | Vector ISA: `AltiVec`, `SSE`/`AVX`, `NEON`. |
| `simd_identity.pipeline_bias` | Per-microarchitecture execution-time bias. |
| `simd_identity.vector_width` | SIMD register width in bits. |
| `thermal_entropy.*` | Idle/load temps, variance, sensor count. |
| `instruction_jitter.*` | Mean/stddev of cycle-level jitter over N samples. |
| `behavioral_heuristics.*` | CPUID clean, MAC OUI valid, no hypervisor, DMI authentic. |
| `signature` | Ed25519 signature over the canonical payload. |

## 3. What the node validates

The node does **not** trust self-reported data. The validation pipeline:

1. **Signature check.** Verify the Ed25519 signature over the canonical
   attestation payload. A bad signature is rejected before any hardware logic.
2. **6+1 fingerprint checks.** Run the hardware fingerprint pipeline (clock
   skew, cache timing, SIMD identity, thermal entropy, instruction jitter,
   anti-emulation) plus the temporal-consistency check. See
   [hardware fingerprinting](../hardware-fingerprinting.md).
3. **SIMD cross-validation.** Confirm the reported SIMD features are
   consistent with the claimed architecture (a claimed G4 must not report
   AVX2).
4. **ROM clustering.** Multiple "different" machines with identical ROM hashes
   indicate an emulator farm; reject.
5. **Timing-distribution analysis.** Real oscillators have imperfections;
   synthetic timing that is too perfect is flagged.
6. **Thermal-anomaly flag.** VMs show uniform thermal response; real hardware
   does not.
7. **Hardware binding / duplicate check.** A fingerprint is bound to one
   wallet. If the same hardware is already enrolled to another wallet, reject
   with `HARDWARE_ALREADY_ENROLLED`.
8. **Enrollment.** On success, record the device in the current epoch's
   enrollment set with its antiquity multiplier.

### Outcome codes

| Result | HTTP | Body | Consequence |
| --- | --- | --- | --- |
| Valid, unique hardware | 200 | `{"enrolled": true, "multiplier": 2.5}` | Device enrolled for the epoch |
| VM / emulator detected | 400 | `{"error": "VM_DETECTED"}` | Rewards cut to one billionth |
| Duplicate hardware | 409 | `{"error": "HARDWARE_ALREADY_ENROLLED"}` | Hardware bound to another wallet |

## 4. Nonce and replay handling

- Each attestation carries a server-issued **nonce/challenge** obtained from
  `POST /attestation/challenge`. The miner includes it in the signed payload
  so the node can reject replayed submissions.
- **A nonce is single-use.** Reusing a nonce is rejected. A nonce is consumed
  even when the request is refused, so a rejected submission still advances
  replay protection.
- **Binding.** The signature covers the canonical payload *including* the
  nonce and timestamp, so a captured attestation cannot be re-submitted as a
  fresh one, and cannot be replayed against a different wallet.
- **Cross-network replay.** Signed transfers (not attestations) additionally
  bind a `chain_id` (e.g. `rustchain-mainnet-v2`) returned by
  `GET /network/info`. Nodes reject chain-less signed transfers once chain
  binding is enforced. The catalog's payment instructions carry the same
  `chain_id` so a payment cannot be replayed on another network.

The nonce-binding work is tracked as an in-progress hardening item (see the
Nonce Binding bounty). Until it is fully enforced, treat nonces as advisory
on read paths and authoritative on attestation writes.

> Note: the live node registers the attestation write paths as `/attest/challenge`
> and `/attest/submit` (v2 integrated server); the `/attestation/*` names are
> the canonical form used in this documentation set and in the read-only API
> contract. Both resolve on the running node; prefer the `/attestation/*` form
> for new clients.

## 5. Enrollment and per-slot re-attestation

- Enrollment is per-epoch. A device enrolled in epoch N is not automatically
  enrolled in epoch N+1; it must keep attesting.
- Miners re-attest every slot (~10 minutes). A device that has not attested in
  ~20 minutes is treated as **inactive** and excluded from that epoch's
  settlement (the `last_attest > now - 1200` filter).
- Inactive miners do not earn a share of the pot for that epoch.

## 6. End-to-end timeline

```
T+0s     Miner starts; client collects system info
T+1s     6+1 fingerprint checks run locally
T+2s     Payload assembled and Ed25519-signed
T+3s     POST /attestation/challenge  -> server nonce
T+4s     POST /attestation/submit     -> signature + fingerprint + nonce
T+5s     Node validates: signature, 6+1 checks, SIMD cross-check, ROM clustering
T+6s     Node enrolls device (or rejects) -> 200 / 400 / 409
...
T+600s   Next slot: miner re-attests
...
Slot 144 Epoch close: settlement + Ergo anchoring
```

## 7. Where this is enforced in code

| Concern | Location |
| --- | --- |
| v1 read + attestation routes | `node/api_v1.py` (`/epoch`, `/miners`, `/attestations`, `/governance/proposals`) |
| v2 integrated RIP-200 server | `node/rustchain_v2_integrated_v2.2.1_rip200.py` (`/attest/challenge`, `/attest/submit`, `/epoch`, `/network/info`) |
| Reward settlement (RIP-200) | `node/rewards_implementation_rip200.py` (`/rewards/settle`, `/wallet/balance`) |
| Signed transfers (chain binding) | `wallet/rustchain_signed_transfer.py` |
| Hardware fingerprint checks | `node/` fingerprint modules; research notes in [`docs/attestation_fuzzing.md`](../attestation_fuzzing.md) |

## 8. Further reading

- [Protocol overview](./overview.md) — consensus, roles, multipliers
- [Epoch settlement](./epoch-settlement.md) — reward math after enrollment
- [Hardware fingerprinting](../hardware-fingerprinting.md) — the 6+1 checks in depth
- [API reference](./api-reference.md) — the exact endpoints
- Canonical attestation contract: [API.md](../API.md) and [read-only API contract](../READ_ONLY_API_CONTRACT.md)