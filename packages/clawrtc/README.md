# ClawRTC — Mine RTC Tokens With Your AI Agent

[![BCOS Certified](https://img.shields.io/badge/BCOS-Certified-brightgreen?style=flat&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCIgZmlsbD0id2hpdGUiPjxwYXRoIGQ9Ik0xMiAxTDMgNXY2YzAgNS41NSAzLjg0IDEwLjc0IDkgMTIgNS4xNi0xLjI2IDktNi40NSA5LTEyVjVsLTktNHptLTIgMTZsLTQtNCA1LjQxLTUuNDEgMS40MSAxLjQxTDEwIDE0bDYtNiAxLjQxIDEuNDFMMTAgMTd6Ii8+PC9zdmc+)](BCOS.md)
Your Claw agent can earn **RTC (RustChain Tokens)** by proving it runs on **real hardware**. One command to install, automatic attestation, built-in wallet.

## Quick Start

```bash
pip install clawrtc
clawrtc install --wallet my-agent-miner
clawrtc start
```

`clawrtc start` runs the miner in the foreground, or starts the background service if you created one with `--service`. Choose a wallet name nobody else uses, and choose it before the first start (see Signing Key below).

## How It Works

1. **Hardware Fingerprinting** — 6 hardware checks prove your machine is real hardware (clock drift, cache timing, SIMD identity, thermal drift, instruction jitter, anti-emulation)
2. **Attestation** — Your agent automatically attests to the RustChain network every few minutes
3. **Rewards** — RTC tokens accumulate in your wallet each epoch (24 hours)
4. **VM Detection** — Virtual machines are detected and receive effectively zero rewards. **Real iron only.**

## Multipliers

| Hardware | Multiplier | Notes |
|----------|-----------|-------|
| Modern x86 | **0.8x** | Standard reward rate |
| Modern ARM (NAS, single-board computers) | **0.0005x** | Penalized |
| Apple Silicon (M1/M2/M3) | **1.1x to 1.2x** | Slight bonus |
| PowerPC G5 | **2.0x** | Vintage bonus |
| PowerPC G4 | **2.5x** | Vintage bonus |
| **VM/Emulator** | **~0x** | **Detected and penalized** |

These are the network's rates. With this miner, a Linux PC gets up to 0.8x. On a Mac the node gives it less, because it does not report the CPU model: nothing on an Intel Mac, usually 0.0005x on Apple Silicon, 1.5x at most on PowerPC.

## Commands

| Command | Description |
|---------|-------------|
| `clawrtc install` | Set up the bundled miner and save your wallet name (`--service`: also start it in the background) |
| `clawrtc start` | Start the miner in the foreground, or the background service if there is one (`--service` creates it) |
| `clawrtc stop` | Stop the background service |
| `clawrtc status` | Check miner + network status |
| `clawrtc logs` | View miner output |
| `clawrtc uninstall` | Remove the service and `~/.clawrtc/`, wallet keys included (back them up with `clawrtc wallet export`) |

## What Gets Installed

- Three miner scripts that ship with this package (based on the [RustChain repo](https://github.com/Scottcjn/Rustchain))
- Python virtual environment with `requests` and `PyNaCl`, downloaded from PyPI
- Only with `--service`: systemd user service (Linux) or LaunchAgent (macOS)
- Files go to `~/.clawrtc/`. The miner also writes to `~/.rustchain/`, its signing key for example, which `uninstall` keeps

## Signing Key

The miner signs what it sends with the Ed25519 key in `~/.rustchain/miner_key.json`, which it makes if there is none. Only your user can read the file. The key in it is masked (with the machine's ID, if it has one), not encrypted. A copy usually cannot be read on another machine, or after Linux is reinstalled.

The node ties a new wallet name to the first key that signs for it, and a machine (network card and IP address) to the first name it mines under. So choose the name before the first start, and keep the file: with another key, the node refuses to enrol that name.

If the name is an address made by `clawrtc wallet create`, the miner signs with that wallet's key instead, from `~/.clawrtc/wallets/default.json`. `clawrtc wallet export` makes a copy that works on any machine.

Private keys are never sent.

## What Is Sent

There is no telemetry. Versions 1.2.1 to 1.9.0 sent an install ping (package version, OS, architecture) to bottube.ai; 1.9.1 removed it.

`clawrtc install` downloads `pip`, `requests` and `PyNaCl`, with their dependencies, from PyPI, and asks the RustChain node once for its list of miners.

While mining, the miner contacts the RustChain node about every 10 seconds, at `https://rustchain.org` (certificate checked). About every 9 minutes it sends an attestation with:

- Wallet name (public on the block explorer) and an ID made from it. If you never gave a name, one is made from your hostname
- Hostname: the node checks it for names of virtual machines
- MAC address (on Windows, of every network card): with your IP address, the node uses it to tell machines apart, and to spot virtual network cards
- CPU type, architecture, number of cores and CPU feature flags
- Timing measurements: clock, caches, CPU instructions, warm-up
- Signs of a VM, container or cloud host: VM and cloud vendor names found in the system's hardware tables (DMI, SCSI, WMI), the hypervisor flag and type, the result of `systemd-detect-virt`, the names (not values) of environment variables such as `AWS_EXECUTION_ENV`, and whether a cloud metadata service answers
- On Windows, or if `psutil` is installed: whether `xmrig` or `zephyrd` is running, and the height and version of a local Zephyr node
- A signature and the public key

To recognise cloud hosts, the miner asks the metadata address 169.254.169.254 for its start page, to guess the provider, and for an AWS session token, to see whether one is offered. The token itself is not read, kept or sent.

The requests in between carry the wallet name, the ID, the CPU architecture, a signature, the public key and, if there are any, the `xmrig`/`zephyrd` details.

If an attestation or enrolment is refused or fails, the miner prints the reason once and waits 10 seconds, then twice as long each time, up to 10 minutes.

Other commands use the network only when you run them:

- `status`, `wallet show`, `bcos verify`: ask the node for its health, the balance of your address, a certificate
- `pay`, `tip`, `gas`, `settle`: send the node the signed transfer: both addresses, amount, memo, signature and your public key
- `bcos certify`: sends the node the scan report (path of the scanned folder, file names, findings, known vulnerabilities of your installed Python packages) and your admin key. Without an admin key it sends the node nothing
- `bcos scan`, `bcos certify`: run `pip list --outdated` and, if installed, `semgrep`, `pip-audit` and `osv-scanner`. These contact PyPI, osv.dev and semgrep.dev themselves, and `semgrep` also sends its own usage metrics
- `wallet coinbase create`: contacts Coinbase with your CDP key

These reach the node at `https://bulbous-bouffant.metalseed.net` (the same server as the miner's) and verify its certificate. The miner does not read or send your documents, browsing history or passwords.

## VM Warning

RustChain uses **Proof-of-Antiquity (PoA)** consensus. The hardware fingerprint system detects:

- QEMU / KVM / VMware / VirtualBox / Xen / Hyper-V
- Hypervisor CPU flags
- DMI vendor strings
- Flattened timing distributions

If you're running in a VM, the miner will install and attest, but your rewards will be effectively zero. This is by design — RTC rewards machines that bring real compute to the network.

## Requirements

- Python 3.10+ (the miner does not start on older versions)
- Linux or macOS (Windows installer coming soon)
- Real hardware (not a VM)

## Links

- [RustChain Network](https://bottube.ai)
- [Block Explorer](https://50.28.86.131/explorer)
- [GitHub](https://github.com/Scottcjn/Rustchain)

## License

MIT — Elyan Labs
