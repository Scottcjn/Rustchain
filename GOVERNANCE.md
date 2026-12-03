# RustChain Governance

Last updated: 2026-12-03

This document says who makes decisions in RustChain, how they are made, and
how security issues are handled. It describes how the project actually works
today, not an aspiration.

## Model

RustChain is a **maintainer-led** open source project run by Elyan Labs.
The project has one lead maintainer, who has final say. Contributors shape the
project through pull requests, issues, reviews and RIP proposals.

| Role | Who | Responsibilities |
|------|-----|------------------|
| Lead maintainer | [@Scottcjn](https://github.com/Scottcjn) | Final decisions, releases, merges to `main`, node operations, payouts |
| Security lead | [@Scottcjn](https://github.com/Scottcjn) | Triage of private vulnerability reports, coordinated disclosure, advisories |
| Contributors | Anyone with a merged PR | Code, docs, reviews, bug and security reports |
| Project automation | Clearly labeled bot accounts | Labeling, CI and payout bookkeeping. These accounts never decide anything on their own |

When the project adds maintainers, they will be listed here by pull request.

## How decisions are made

- **Everyday changes** (bug fixes, docs, tests, ports): reviewed and merged
  through pull requests. Small, focused PRs are preferred (see
  [CONTRIBUTING.md](CONTRIBUTING.md)).
- **Security-sensitive paths** (`.github/`, `actions/`, reward actions, and
  other paths listed in [`.github/CODEOWNERS`](.github/CODEOWNERS)) require code-owner
  review. Repository rulesets enforce this on `main`.
- **Protocol and economic changes** (consensus, attestation rules, reward
  weights, token supply) go through a **RIP** (RustChain Improvement
  Proposal) that is discussed in public before it is implemented. Supply and
  allocation rules from RIP-0004 change only through a new RIP.
- **Disagreements** are discussed in the issue or PR first. If they are still
  unresolved, the lead maintainer decides and writes down the reason.

## Security process

Vulnerability handling follows [SECURITY.md](SECURITY.md):

- Report privately through GitHub Private Vulnerability Reporting.
- Response targets: acknowledgment within 48 hours, triage within 5 business
  days, a fix or mitigation plan within 30 to 45 days, and coordinated
  disclosure within 90 days.
- Fixed issues are published as GitHub Security Advisories.
- Only the lead maintainer, or project automation acting on the lead
  maintainer's explicit instruction, can authorize bounty payouts.

## Releases and supply chain

- `main` is protected: changes land only through reviewed pull requests.
- Dependencies are tracked by Dependabot (see [DEPENDABOT.md](DEPENDABOT.md)).
- Admin keys and node credentials are never committed. They live in
  environment files on the nodes and are rotated after any suspected exposure.

## Code of conduct

Everyone taking part is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md). The lead maintainer enforces it.

## Changing this document

Changes to this file are made by pull request and need the lead maintainer's
approval.
