#!/bin/bash
# SPDX-License-Identifier: MIT
#
# Modern TLS for Mac OS X 10.5 Leopard on PowerPC, so the RustChain Mac miner
# can talk to https://rustchain.org with certificate verification.
#
# Builds, entirely under $PREFIX (default ~/opt), without sudo and without
# touching the system Perl, OpenSSL or Python:
#   1. Perl 5.44.0      (OpenSSL 3 needs Perl >= 5.10; Leopard ships 5.8.8)
#   2. OpenSSL 3.5.10   (LTS; PowerPC AltiVec assembly enabled)
#   3. Python 3.12.16   (+ one patch for pre-10.6 thread IDs), pip
#   4. Mozilla CA bundle as OpenSSL's default trust store
#
# Tested on a Power Mac G5 (10.5.9) on 2026-12-04: OpenSSL `make test` passes
# (run with TZ=UTC; see README), Python test_ssl/test_hashlib/test_hmac pass,
# TLS 1.3 to pypi.org, `pip install requests` works. Untested on 10.4 Tiger.
#
# Leopard's own curl cannot download over modern HTTPS, so fetch these files
# on another computer and copy them into SRC_DIR first:
#   https://www.cpan.org/src/5.0/perl-5.44.0.tar.gz
#   https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz
#   https://www.python.org/ftp/python/3.12.16/Python-3.12.16.tgz
#   https://curl.se/ca/cacert.pem  and  https://curl.se/ca/cacert.pem.sha256
#
# Needs GCC 10 at /usr/local/gcc-10 for Python 3.12 (Apple gcc 4.0.1 is too old
# for Python's C11 code); prebuilt PowerPC GCC 10:
#   https://github.com/Scottcjn/ppc-compilers
#
# Usage:  SRC_DIR=~/leopard-tls-src ./build_leopard_tls.sh
#         RUN_TESTS=1 also runs OpenSSL's full test suite (about 70 min on a G5).
# Each stage is skipped if its result is already installed, so a failed run
# can simply be started again.
set -euo pipefail

SRC_DIR=${SRC_DIR:-$HOME/leopard-tls-src}
PREFIX=${PREFIX:-$HOME/opt}
BUILD_DIR=${BUILD_DIR:-$HOME/leopard-tls-build}
JOBS=${JOBS:-2}
RUN_TESTS=${RUN_TESTS:-0}
GCC10=${GCC10:-/usr/local/gcc-10/bin/gcc}
HERE=$(cd "$(dirname "$0")" && pwd)

PERL_V=5.44.0;    PERL_SHA=3b855066b92491cb40e86affb1ca57d1a388aa43e51b91c7806a32c2f65f96c3
OSSL_V=3.5.10;    OSSL_SHA=809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03
PY_V=3.12.16;     PY_SHA=710c3e75dac8b2f258d9cd0f76e5c4c2e9175fac9e249c98901552f7cf33b7dd

PERL_PREFIX=$PREFIX/perl-5.44
OSSL_PREFIX=$PREFIX/openssl-3.5
PY_PREFIX=$PREFIX/python-3.12

say() { echo "== $* ($(date))"; }
die() { echo "ERROR: $*" >&2; exit 1; }

sha256_of() {
    # Leopard has no shasum and its openssl 0.9.7 has no sha256.
    if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
    elif [ -x "$PERL_PREFIX/bin/perl" ]; then
        "$PERL_PREFIX/bin/perl" -MDigest::SHA -e 'print Digest::SHA->new(256)->addfile($ARGV[0])->hexdigest' "$1"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
    elif command -v python >/dev/null 2>&1; then  # Leopard's own Python 2.5 has hashlib
        python -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
    else die "no SHA-256 tool (need shasum or python)"; fi
}

check() {  # file expected-sha256
    [ -f "$SRC_DIR/$1" ] || die "missing $SRC_DIR/$1 (see the download list at the top of this script)"
    local got; got=$(sha256_of "$SRC_DIR/$1")
    [ "$got" = "$2" ] || die "$1 sha256 mismatch: got $got, expected $2"
    echo "   ok $1"
}

[ "$(uname -p)" = powerpc ] || echo "warning: this was written for PowerPC Macs (uname -p = $(uname -p))"
[ -x "$GCC10" ] || die "GCC 10 not found at $GCC10 (set GCC10=..., see ppc-compilers)"

say "checking sources in $SRC_DIR"
check perl-$PERL_V.tar.gz "$PERL_SHA"
check openssl-$OSSL_V.tar.gz "$OSSL_SHA"
check Python-$PY_V.tgz "$PY_SHA"
[ -f "$SRC_DIR/cacert.pem" ] && [ -f "$SRC_DIR/cacert.pem.sha256" ] || die "missing cacert.pem / cacert.pem.sha256"
[ "$(sha256_of "$SRC_DIR/cacert.pem")" = "$(cut -d' ' -f1 "$SRC_DIR/cacert.pem.sha256")" ] \
    || die "cacert.pem does not match cacert.pem.sha256"
echo "   ok cacert.pem"
mkdir -p "$BUILD_DIR" "$PREFIX"

# 1. Perl ------------------------------------------------------------------
if [ ! -x "$PERL_PREFIX/bin/perl" ]; then
    say "building Perl $PERL_V"
    cd "$BUILD_DIR" && rm -rf perl-$PERL_V && tar xzf "$SRC_DIR/perl-$PERL_V.tar.gz" && cd perl-$PERL_V
    ./Configure -des -Dprefix="$PERL_PREFIX" -Dcc=/usr/bin/gcc -Dman1dir=none -Dman3dir=none
    make -j"$JOBS"
    make install
fi
"$PERL_PREFIX/bin/perl" -v | sed -n 2p

# 2. OpenSSL ---------------------------------------------------------------
if [ ! -f "$OSSL_PREFIX/lib/libssl.3.dylib" ]; then
    say "building OpenSSL $OSSL_V"
    cd "$BUILD_DIR" && rm -rf openssl-$OSSL_V && tar xzf "$SRC_DIR/openssl-$OSSL_V.tar.gz" && cd openssl-$OSSL_V
    # Flags follow Tigerbrew's openssl3 formula: no-quic (flaky test upstream),
    # OPENSSL_USE_USLEEP (nanosleep test failure on Leopard).
    PATH="$PERL_PREFIX/bin:$PATH" PERL="$PERL_PREFIX/bin/perl" CC=/usr/bin/gcc \
        ./Configure darwin-ppc-cc --prefix="$OSSL_PREFIX" --openssldir="$OSSL_PREFIX/ssl" \
        no-makedepend no-quic no-ssl3 no-ssl3-method no-zlib -DOPENSSL_USE_USLEEP
    PATH="$PERL_PREFIX/bin:$PATH" make -j"$JOBS"
    if [ "$RUN_TESTS" = 1 ]; then
        # TZ=UTC: test_asn1_time's helper ignores daylight saving where timegm()
        # is not used, so it fails by one hour in DST time zones.
        # DYLD_LIBRARY_PATH: providers/legacy.dylib links libcrypto by its install
        # path, which does not exist until `make install`; test_includes points
        # the loader at the build tree only on AIX, so do it here for Darwin.
        PATH="$PERL_PREFIX/bin:$PATH" TZ=UTC DYLD_LIBRARY_PATH="$PWD" HARNESS_JOBS="$JOBS" make test
    fi
    PATH="$PERL_PREFIX/bin:$PATH" make install_sw install_ssldirs
fi
cp "$SRC_DIR/cacert.pem" "$OSSL_PREFIX/ssl/cert.pem"
"$OSSL_PREFIX/bin/openssl" version

# 3. Python ----------------------------------------------------------------
if [ ! -x "$PY_PREFIX/bin/python3.12" ]; then
    say "building Python $PY_V"
    cd "$BUILD_DIR" && rm -rf Python-$PY_V && tar xzf "$SRC_DIR/Python-$PY_V.tgz" && cd Python-$PY_V
    for p in "$HERE"/patches/python-$PY_V-*.patch; do patch -p1 < "$p"; done
    MACOSX_DEPLOYMENT_TARGET=10.5 CC="$GCC10" CXX="${GCC10%gcc}g++" \
        ./configure --prefix="$PY_PREFIX" --with-openssl="$OSSL_PREFIX" \
        --with-openssl-rpath=auto --without-ensurepip
    MACOSX_DEPLOYMENT_TARGET=10.5 make -j"$JOBS"
    make install
    "$PY_PREFIX/bin/python3.12" -m ensurepip --upgrade
fi

# 4. Proof -----------------------------------------------------------------
say "checking HTTPS"
"$PY_PREFIX/bin/python3.12" - <<'PY'
import ssl, urllib.request
print("Python ssl:", ssl.OPENSSL_VERSION)
r = urllib.request.urlopen("https://rustchain.org/health", context=ssl.create_default_context(), timeout=30)
print("https://rustchain.org/health ->", r.status, "(certificate verified)")
PY
say "done. Next: $PY_PREFIX/bin/python3.12 -m pip install requests"
