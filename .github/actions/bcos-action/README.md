# BCOS v2 GitHub Action

[![BCOS](https://img.shields.io/badge/BCOS-v2-blue)](https://rustchain.org/bcos/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Reusable GitHub Action that any repo can use to run **BCOS v2** (Beacon Certified Open Source) scans.

## Features

- 🛡️ **Trust Score Scanning** - Automated repository scanning with transparent scoring
- 📊 **PR Comments** - Posts score badge and detailed breakdown to pull requests
- 🔗 **RustChain Attestation** - On merge, submits a signed attestation to a RustChain node (opt-in, needs your own signing key)
- 📦 **Artifact Generation** - Produces JSON attestation reports as workflow artifacts
- 🎯 **Tier Support** - Supports L0 (automation), L1 (agent review), L2 (human review)

## Usage

### Basic Usage

```yaml
name: BCOS Scan

on:
  pull_request:
    branches: [main]

jobs:
  bcos-scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      
      - name: Run BCOS Scan
        uses: Scottcjn/Rustchain/.github/actions/bcos-action@main
        id: bcos
        with:
          tier: L1
          
      - name: Show Results
        run: |
          echo "Trust Score: ${{ steps.bcos.outputs.trust_score }}/100"
          echo "Cert ID: ${{ steps.bcos.outputs.cert_id }}"
          echo "Tier Met: ${{ steps.bcos.outputs.tier_met }}"
```

### Advanced Usage (L2 with Human Reviewer)

```yaml
name: BCOS L2 Scan

on:
  pull_request:
    branches: [main]

jobs:
  bcos-scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      
      - name: Run BCOS L2 Scan
        uses: Scottcjn/Rustchain/.github/actions/bcos-action@main
        id: bcos
        with:
          tier: L2
          reviewer: ${{ github.event.pull_request.requested_reviewers[0].login }}
          node-url: https://rustchain.org
          post-comment: true
          anchor-on-merge: true
          
      - name: Download Attestation
        uses: actions/download-artifact@v4
        with:
          name: bcos-attestation-${{ github.sha }}
```

### Custom Repository Path

```yaml
- name: Scan Subdirectory
  uses: Scottcjn/Rustchain/.github/actions/bcos-action@main
  with:
    repo-path: ./packages/core
    tier: L1
```

## Inputs

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `tier` | Certification tier (L0, L1, or L2) | No | `L1` |
| `reviewer` | Human reviewer name (required for L2) | No | `''` |
| `node-url` | RustChain node URL for anchoring | No | `https://rustchain.org` |
| `repo-path` | Path to repository to scan | No | `.` |
| `commit-sha` | Commit SHA to scan (auto-detected) | No | `''` |
| `github-token` | GitHub token for PR comments | No | `${{ github.token }}` |
| `post-comment` | Post PR comment with score badge | No | `true` |
| `anchor-on-merge` | On merge, submit the attestation to the node. Does nothing unless `signing-key` is set | No | `true` |
| `engine-ref` | Full 40-character commit SHA of `Scottcjn/Rustchain` to fetch `tools/bcos_engine.py` from. Empty = built-in minimal scanner | No | `''` |
| `engine-sha256` | Optional sha256 of `bcos_engine.py` at `engine-ref`; the fetch fails on mismatch | No | `''` |
| `engine-path` | Path to a `bcos_engine.py` already in the workspace (takes priority over `engine-ref`) | No | `''` |
| `signing-key` | Ed25519 seed, 64 hex characters, from a repository secret. Signs the attestation | No | `''` |
| `rtc-admin-key` | Node operator only. Leave empty in any other repository | No | `''` |

## Outputs

| Output | Description |
|--------|-------------|
| `trust_score` | Trust score (0-100) |
| `cert_id` | BCOS certification ID (e.g., `BCOS-a1b2c3d4`) |
| `tier_met` | Whether the tier threshold was met (`true`/`false`) |
| `report-json` | Full JSON report (base64 encoded) |
| `commitment` | BLAKE2b commitment hash for on-chain anchoring |
| `engine` | Which scanner produced the score: `bcos_engine` or `minimal` |
| `report_path` | Absolute path of the JSON report written by the scan |

## Trust Tiers

| Tier | Threshold | Requirements |
|------|-----------|--------------|
| **L0** | ≥40 points | License scan, SBOM, basic checks |
| **L1** | ≥60 points | L0 + agent reviews, security checklist |
| **L2** | ≥80 points | L1 + human reviewer signature |

### Score Breakdown

| Component | Max Points |
|-----------|------------|
| License Compliance | 20 |
| Vulnerability Scan | 25 |
| Static Analysis | 20 |
| SBOM Completeness | 10 |
| Dependency Freshness | 5 |
| Test Evidence | 10 |
| Review Attestation | 10 |

## PR Comment Example

When `post-comment: true`, the action posts a comment like:

```markdown
## 🛡️ BCOS v2 Scan Results

| Metric | Value |
|--------|-------|
| Trust Score | ![Trust Score](https://img.shields.io/badge/BCOS-75/100-green) |
| Tier | L1 ✅ |
| Cert ID | `BCOS-a1b2c3d4` |
| Commit | `abc123ef` |

<details>
<summary>Score Breakdown</summary>
...
</details>
```

## Which scanner runs

By default the action uses a small built-in scanner (license file, README,
tests directory, CI config). It is a quick signal, not the BCOS engine, and the
`engine` output is `minimal`.

To run the real engine (`tools/bcos_engine.py`: SPDX, Semgrep, OSV, SBOM,
dependency freshness, test evidence, review), pin it to a commit:

```yaml
- uses: Scottcjn/Rustchain/.github/actions/bcos-action@main
  with:
    tier: L1
    engine-ref: a5a208579f7fcd95330f2f8c9bc80e8a6917a9e8
    engine-sha256: 0ee9523fa1a4e95c1496e2bc83c0c3e96338e74c51d5b4fa56ab792f12bc6bb5
```

`engine-ref` must be a full commit SHA, not a branch or tag, because the file
is executed in your workflow. Inside this repository use
`engine-path: tools/bcos_engine.py` instead. If an engine is requested and
cannot be loaded, the step fails; it does not fall back to the minimal scanner.

Scores from the two scanners are not comparable. A repository that passes with
the minimal scanner can fail with the engine.

## Attestation and anchoring

What the node accepts:

| Route | Who can call it |
|-------|-----------------|
| `POST /bcos/attest` | Anyone with an Ed25519 signature over the report's commitment, or the node operator's admin key |
| `POST /api/v1/bcos/anchor` | Node operator only (admin key) |

So from your own repository you can **attest** a certificate, which makes it
verifiable at `https://rustchain.org/bcos/verify/<cert_id>` and gives it a
badge. You cannot write it to the RustChain ledger yourself; anchoring is done
by the node operator.

To attest on merge:

1. Generate a key once and store the seed as a repository secret:
   ```
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
2. Use the real engine (the node recomputes the commitment, so reports from
   the minimal scanner are not accepted) and pass the secret:
   ```yaml
   on:
     pull_request:
       types: [opened, synchronize, closed]
   ...
       with:
         engine-ref: a5a208579f7fcd95330f2f8c9bc80e8a6917a9e8
         signing-key: ${{ secrets.BCOS_SIGNING_KEY }}
   ```

The signature proves which key submitted the report. The node does not keep a
list of trusted keys, so it does not by itself prove who owns that key. Publish
your public key if you want others to be able to check it.

Secrets are not available to workflows triggered from forks, so attestation
only runs for pull requests from branches of the same repository. Without a
`signing-key` the step prints a note and succeeds.

`rtc-admin-key` is the node's own admin secret. It is for the node operator's
repositories. Do not ask for it and do not set it anywhere else.

## Artifacts

The action uploads the following artifacts:

- `bcos-attestation-<sha>.json` - Full BCOS attestation report

## Requirements

The action requires Python 3.11+ and installs these dependencies:

- `semgrep` - Static analysis
- `pip-audit` - Vulnerability scanning
- `cyclonedx-bom` - SBOM generation
- `pip-licenses` - License compliance
- `pynacl` - only when `signing-key` is set

Missing tools result in partial credit for affected checks.

## Verification

Verify attestations at: https://rustchain.org/bcos/

## License

MIT License - see [LICENSE](LICENSE) file.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Run BCOS L1 scan on your PR
4. Merge after review

## Support

- Documentation: https://rustchain.org/bcos/
- Issues: https://github.com/Scottcjn/Rustchain/issues
- Spec: https://github.com/Scottcjn/Rustchain/blob/main/docs/BEACON_CERTIFIED_OPEN_SOURCE.md
