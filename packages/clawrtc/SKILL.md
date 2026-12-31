# ClawRTC

Mine RTC tokens with your AI agent using Proof-of-Antiquity consensus.

## What It Does

- **One-command setup**: `pip install clawrtc && clawrtc install --wallet my-agent`
- **Hardware fingerprinting**: 6 hardware checks prove your machine is real (clock drift, cache timing, SIMD identity, thermal entropy, instruction jitter, anti-emulation)
- **Automatic attestation**: Attests to the RustChain network every few minutes
- **Per-epoch rewards**: RTC tokens accumulate in your wallet each epoch (24 hours)
- **VM detection**: Virtual machines are detected and receive effectively zero rewards

## Security

- **No telemetry** — versions 1.2.1 to 1.9.0 sent an install ping (package version, OS, architecture) to bottube.ai; 1.9.1 removed it
- **HTTPS** — the miner talks to `https://rustchain.org`, the `clawrtc` command to `https://bulbous-bouffant.metalseed.net` (the same server). Both verify the certificate
- **Miner scripts are bundled** — `clawrtc install` downloads only `pip`, `requests` and `PyNaCl`, with their dependencies, from PyPI
- **Signed** — the miner signs with the key in `~/.rustchain/miner_key.json`, which it makes if there is none. Only your user can read the file; the key in it is masked (with the machine's ID, if it has one), not encrypted, and a copy usually cannot be read on another machine or after Linux is reinstalled. The node ties a new wallet name to this key, and a machine (network card and IP address) to the first name it mines under: choose a name nobody else uses before the first start, and keep the file. An address made by `clawrtc wallet create` signs with that wallet's key instead, from `~/.clawrtc/wallets/default.json`. Private keys are never sent
- **Asks first** — `clawrtc install` shows what it does and what is sent, then asks. `--yes` and `clawrtc mine --wallet` show it without asking
- **Dry-run mode** — `clawrtc install --dry-run` previews without installing
- **Hashes** — `clawrtc install --verify` shows the SHA256 of the three miner scripts
- **Uninstall** — `clawrtc uninstall` removes the service and `~/.clawrtc/`, wallet keys included (back them up with `clawrtc wallet export`). What the miner wrote to `~/.rustchain/`, such as its signing key, is kept
- **No background service by default** — must explicitly pass `--service` to enable
- **Source available** — the package is plain Python (MIT). The miner scripts and the node come from https://github.com/Scottcjn/Rustchain

### What Data Is Sent

`clawrtc install` downloads from PyPI (see above) and asks the RustChain node once for its list of miners.

While mining, the miner contacts the RustChain node about every 10 seconds. About every 9 minutes it sends an attestation with:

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

The miner does not read or send your documents, browsing history or passwords.

## Install

```bash
pip install clawrtc
```

## Usage

```bash
# Install miner + configure wallet
clawrtc install --wallet my-agent

# Start mining (foreground)
clawrtc start

# Check status
clawrtc status

# View logs
clawrtc logs

# Stop the background service
clawrtc stop

# Uninstall
clawrtc uninstall
```

## Multipliers

| Hardware | Multiplier |
|----------|-----------|
| Modern x86 | 0.8x |
| Modern ARM (NAS, single-board computers) | 0.0005x |
| Apple Silicon (M1-M3) | 1.1x to 1.2x |
| PowerPC G5 | 2.0x |
| PowerPC G4 | 2.5x |
| VM/Emulator | ~0x (detected and penalized) |

These are the network's rates. With this miner, a Linux PC gets up to 0.8x. On a Mac the node gives it less, because it does not report the CPU model: nothing on an Intel Mac, usually 0.0005x on Apple Silicon, 1.5x at most on PowerPC.

## Coinbase Wallet (v1.5.0)

```bash
# Create a Coinbase Base wallet
pip install clawrtc[coinbase]
clawrtc wallet coinbase create

# Show wallet info
clawrtc wallet coinbase show

# Link existing Base address
clawrtc wallet coinbase link 0xYourBaseAddress

# USDC → wRTC swap guide
clawrtc wallet coinbase swap-info
```

Requires CDP credentials from [portal.cdp.coinbase.com](https://portal.cdp.coinbase.com) for auto-creation. Manual linking works without credentials.

## Links

- Source: https://github.com/Scottcjn/Rustchain/tree/main/packages/clawrtc
- PyPI: https://pypi.org/project/clawrtc/
- npm: https://www.npmjs.com/package/clawrtc
- Block Explorer: https://rustchain.org/explorer
- Agent Wallets: https://rustchain.org/wallets.html
- RustChain: https://rustchain.org
- BoTTube: https://bottube.ai
