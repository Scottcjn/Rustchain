# RustChain Miner (Windows)

This directory contains the Windows miner and a buildable installer.

## Contents

- `rustchain_windows_miner.py`: legacy Windows GUI miner (run from source).
- `fingerprint_checks.py`: hardware fingerprint helpers used by miners.
- `miner_crypto.py`: Ed25519 signing for attestations (needs PyNaCl).
- `installer/`: packaged build pipeline for a Windows `.exe` plus an Inno Setup installer.
  - `installer/src/rustchain_windows_miner.py`: packaged miner (GUI + PoA loop).
  - `installer/build_miner.py` and `installer/RustChainMiner.spec`: PyInstaller build.
  - `installer/rustchain_setup.iss`: Inno Setup script (produces `RustChainSetup_vX.Y.Z.exe`).
  - `installer/scripts/*.bat`: Start/Stop/Open Logs helpers.

## Build (Windows)

Follow `installer/README.md`.

## Running from source: signing

Keep `miner_crypto.py` (and `fingerprint_checks.py`) in the same folder as
`rustchain_windows_miner.py` and install the dependencies with
`python -m pip install -r requirements-miner.txt` (`requests` + `PyNaCl`).
`rustchain_miner_setup.bat` does both and stops with an error if either step
fails.

If `miner_crypto.py` or PyNaCl is missing, the miner prints one
`[SIGNING][WARN]` line and sends its attestations **unsigned** (no
`signature` / `public_key` fields). The node only accepts those two fields
together: an attestation carrying just one of them is rejected with
`400 INCOMPLETE_SIGNATURE`. If you see that error, you are running an old copy
of the miner — update it.

When the node rejects an attestation with a 4xx status, the miner waits before
trying again (10 s, doubling up to 10 minutes) instead of retrying every loop.
