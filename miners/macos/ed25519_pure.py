# SPDX-License-Identifier: MIT
"""Pure-Python Ed25519 signing (RFC 8032), for Macs that cannot install PyNaCl.

Old PowerPC Macs (Mac OS X 10.4/10.5) often have a Python 3 without the ssl
module, so pip cannot download PyNaCl, and there is no prebuilt wheel for
ppc anyway. This module provides the small part of ``nacl.signing`` the Mac
miner uses: ``SigningKey(seed)``, ``SigningKey.generate()``,
``key.verify_key.encode()`` and ``key.sign(msg).signature``.

It follows the RFC 8032 section 6 reference algorithm. It is slow (about a
second per signature on a G5) and not constant-time, which is acceptable for a
miner signing one attestation every few minutes on hardware the owner
controls. When PyNaCl is installed the miner uses PyNaCl instead.
"""
import hashlib
import os

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493


def _inv(x):
    return pow(x, _P - 2, _P)


_D = (-121665 * _inv(121666)) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _sha512(data):
    return hashlib.sha512(data).digest()


def _add(p1, p2):
    # Extended twisted Edwards coordinates (X, Y, Z, T).
    a = (p1[1] - p1[0]) * (p2[1] - p2[0]) % _P
    b = (p1[1] + p1[0]) * (p2[1] + p2[0]) % _P
    c = 2 * p1[3] * p2[3] * _D % _P
    d = 2 * p1[2] * p2[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(scalar, point):
    result = (0, 1, 1, 0)
    while scalar > 0:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _recover_x(y, sign):
    x2 = (y * y - 1) * _inv(_D * y * y + 1)
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * _inv(5) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(point):
    zinv = _inv(point[2])
    x = point[0] * zinv % _P
    y = point[1] * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _expand(seed):
    h = _sha512(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(seed):
    """32-byte public key for a 32-byte seed."""
    a, _ = _expand(seed)
    return _compress(_mul(a, _G))


def sign(seed, message):
    """64-byte Ed25519 signature of ``message`` by ``seed``."""
    a, prefix = _expand(seed)
    pub = _compress(_mul(a, _G))
    r = int.from_bytes(_sha512(prefix + message), "little") % _L
    r_enc = _compress(_mul(r, _G))
    k = int.from_bytes(_sha512(r_enc + pub + message), "little") % _L
    s = (r + k * a) % _L
    return r_enc + int.to_bytes(s, 32, "little")


class VerifyKey(object):
    def __init__(self, key_bytes):
        self._key = bytes(key_bytes)

    def encode(self):
        return self._key


class SignedMessage(object):
    def __init__(self, signature, message):
        self.signature = signature
        self.message = message


class SigningKey(object):
    """The subset of nacl.signing.SigningKey the Mac miner uses."""

    def __init__(self, seed):
        seed = bytes(seed)
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be 32 bytes")
        self._seed = seed
        self.verify_key = VerifyKey(public_key(seed))

    @classmethod
    def generate(cls):
        return cls(os.urandom(32))

    def encode(self):
        return self._seed

    def sign(self, message):
        message = bytes(message)
        return SignedMessage(sign(self._seed, message), message)
