# Modern HTTPS for PowerPC Macs (Mac OS X 10.5 Leopard)

Leopard ships OpenSSL 0.9.7 and Python 2.5. Neither can talk to a modern
HTTPS server, so out of the box a G4 or G5 cannot reach
`https://rustchain.org`, and `pip` cannot install anything.

`build_leopard_tls.sh` builds a current, verified TLS stack in your home
folder, without `sudo` and without replacing anything Apple installed:

| Piece | Version | Why |
|---|---|---|
| Perl | 5.44.0 | only to build OpenSSL (it needs Perl 5.10+; Leopard has 5.8.8) |
| OpenSSL | 3.5.10 (LTS) | TLS 1.2/1.3, uses the PowerPC AltiVec assembly |
| Python | 3.12.16 + `pip` | `ssl` module linked to the OpenSSL above |
| CA bundle | Mozilla `cacert.pem` from curl.se | Leopard's root certificates are years out of date |

Python needs one small patch for Mac OS X older than 10.6
(`patches/python-3.12.16-thread-native-id-pre-10.6.patch`): 3.12 asks for a
thread ID with `pthread_threadid_np()`, which arrived in 10.6, so on 10.4/10.5
it uses the thread's Mach port instead.

## What was tested

On a Power Mac G5 (dual 2.0 GHz, Mac OS X 10.5.9), December 2026:

- OpenSSL `make test`: everything passes when run with `TZ=UTC`. With the clock
  in a US time zone, `test_asn1_time` fails by exactly one hour: its test
  helper ignores daylight saving on systems where it does not use `timegm()`.
  The library is not affected. The script runs the tests with `TZ=UTC`.
- A second harness quirk: `test_includes` loads `providers/legacy.dylib`, which
  links libcrypto at its *install* path, so before `make install` it reports
  "Legacy provider is missing". OpenSSL's test script points the loader at the
  build tree only on AIX; the script sets `DYLD_LIBRARY_PATH` to the build tree
  for the test run, and the test then passes.
- Python `test_ssl`, `test_hashlib`, `test_hmac`: 294 tests, 0 failures.
- TLS 1.3 to pypi.org, `pip install requests` from PyPI, and the RustChain Mac
  miner attesting to `https://rustchain.org` with certificate verification.

Not yet tested: 10.4 Tiger (expect more Python patches), G3, G4.

## Building

You need GCC 10 at `/usr/local/gcc-10` (Apple's gcc 4.0.1 still builds Perl
and OpenSSL, but is too old for Python 3.12). A prebuilt PowerPC GCC 10 is in
[Scottcjn/ppc-compilers](https://github.com/Scottcjn/ppc-compilers).

Leopard's `curl` cannot download over modern HTTPS either, so download the
sources on another computer and copy them to the Mac. The script checks each
one's SHA-256 before using it.

```bash
mkdir ~/leopard-tls-src    # put these files in it:
#   https://www.cpan.org/src/5.0/perl-5.44.0.tar.gz
#   https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz
#   https://www.python.org/ftp/python/3.12.16/Python-3.12.16.tgz
#   https://curl.se/ca/cacert.pem
#   https://curl.se/ca/cacert.pem.sha256

./build_leopard_tls.sh                 # about 1 hour on a dual G5
RUN_TESTS=1 ./build_leopard_tls.sh     # add OpenSSL's test suite (about 70 more minutes)
```

Everything goes into `~/opt` (`PREFIX=` changes it). If a stage fails, fix
the cause and run the script again: finished stages are skipped.

## Running the miner over HTTPS

```bash
~/opt/python-3.12/bin/python3.12 -m pip install requests
~/opt/python-3.12/bin/python3.12 ../rustchain_mac_miner_v2.5.py --wallet YOUR-WALLET
```

The miner verifies the node's certificate by default. You do not need PyNaCl:
named wallets sign attestations with the pure-Python signer in
`../ed25519_pure.py` when PyNaCl is not installed.

To keep the CA bundle current, copy a fresh `cacert.pem` (and check it against
`cacert.pem.sha256`) to `~/opt/openssl-3.5/ssl/cert.pem` every few months.

Sources: Perl, OpenSSL (Apache-2.0) and Python (PSF) are fetched from their
upstream releases. Build flags for OpenSSL follow
[Tigerbrew's `openssl3` formula](https://github.com/mistydemeo/tigerbrew/blob/master/Library/Formula/openssl3.rb).
