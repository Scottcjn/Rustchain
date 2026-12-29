# RustChain macOS Miners

## Supported Platforms

### Apple Silicon (M1/M2/M3)
- `rustchain_mac_miner_v2.4.py` - Universal miner with fingerprint attestation
- Multiplier: 0.8x (modern)

### Intel Mac
- `intel/rustchain_mac_miner_v2.4.py` - Same miner, works on Intel
- See `intel/README.md` for deployment details
- Multiplier: 0.8x (modern)

### PowerPC (G4/G5)
- `rustchain_mac_miner_v2.5.py` runs on PowerPC Macs with a modern Python.
  Leopard's own Python and OpenSSL are too old for HTTPS: build a current
  stack in your home folder with [`leopard-tls/`](leopard-tls/README.md)
  (OpenSSL 3.5 + Python 3.12, tested on a G5), then
  `python3.12 -m pip install requests`.
- No PyNaCl needed: without it, attestations are signed by the pure-Python
  Ed25519 signer in `ed25519_pure.py`.
- See `../ppc/` for the native C miners
- Multiplier: G4 2.5x, G5 2.0x (antiquity bonus)

## Auto-Start (launchd)
Copy `launchd/com.rustchain.miner.plist` to `~/Library/LaunchAgents/`
and update paths for your username.

```bash
# Install
cp launchd/com.rustchain.miner.plist ~/Library/LaunchAgents/
# Edit paths in plist, then:
launchctl load ~/Library/LaunchAgents/com.rustchain.miner.plist
```

## Known Deployments
| Host | IP | Type | CPU | Status |
|------|-----|------|-----|--------|
| Sophimacs-Mac-mini | .134 | M2 | Apple M2 | Active |
| Sophias-Mac-Trashcan | .153 | Intel | Xeon E5-1650 v2 | Active |
