"""Verify signed node release manifests before the auto-updater installs anything.

The release workflow writes ``{tag}/release.json``, which lists every published
file with its SHA-256 and size, and signs the exact bytes with Ed25519
(``{tag}/release.json.sig``, base64). The updater only installs a build when
the signature verifies against a key built into this file and the downloaded
file matches the manifest.

Verification is pure Python (RFC 8032, section 6) so the frozen node build
needs no extra crypto dependency. It runs once per update check, so speed
doesn't matter.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

# Public halves of the release signing keys (raw 32 bytes, base64). The private
# key is the NODE_RELEASE_SIGNING_KEY Actions secret. To rotate, add the new key
# here, ship a release signed with the old key, then switch the secret and drop
# the old key in a later release.
RELEASE_PUBLIC_KEYS: tuple[str, ...] = ("4sdpRMNw9C+gyvT/0/ZAg4alh7rypKKDTOJRRrXSe+s=",)

MANIFEST_NAME = "release.json"
SIGNATURE_NAME = "release.json.sig"
MAX_MANIFEST_BYTES = 64 * 1024


class ReleaseVerificationError(Exception):
    """The release manifest or a downloaded file failed verification."""


# --- Ed25519 verification (RFC 8032, section 6) ------------------------------

_P = 2**255 - 19
_Q = 2**252 + 27742317777372353535851937790883648493


def _inv(x: int) -> int:
    return pow(x, _P - 2, _P)


_D = -121665 * _inv(121666) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(a: tuple, b: tuple) -> tuple:
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    aa = (y1 - x1) * (y2 - x2) % _P
    bb = (y1 + x1) * (y2 + x2) % _P
    cc = 2 * t1 * t2 * _D % _P
    dd = 2 * z1 * z2 % _P
    e, f, g, h = bb - aa, dd - cc, dd + cc, bb + aa
    return (e * f, g * h, f * g, e * h)


def _mul(s: int, pt: tuple) -> tuple:
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


def _equal(a: tuple, b: tuple) -> bool:
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _decompress(s: bytes) -> tuple | None:
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


_GY = 4 * _inv(5) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """True if ``signature`` is a valid Ed25519 signature of ``message``."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a = _decompress(public_key)
    if a is None:
        return False
    r_bytes = signature[:32]
    r = _decompress(r_bytes)
    if r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _Q:
        return False
    h = int.from_bytes(hashlib.sha512(r_bytes + public_key + message).digest(), "little") % _Q
    return _equal(_mul(s, _G), _add(r, _mul(h, a)))


# --- Release manifests --------------------------------------------------------


@dataclass(frozen=True)
class ReleaseFile:
    sha256: str
    size: int


def verify_manifest(
    manifest_bytes: bytes,
    signature_text: bytes | str,
    *,
    expected_tag: str,
    public_keys: tuple[str, ...] = RELEASE_PUBLIC_KEYS,
) -> dict[str, ReleaseFile]:
    """Check the signature and tag of a release manifest. Returns its files.

    Raises ReleaseVerificationError on any problem. Nothing in the manifest is
    trusted until the signature has been checked.
    """
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ReleaseVerificationError("release manifest is too large")
    try:
        signature = base64.b64decode(signature_text.strip(), validate=True)
    except (ValueError, TypeError) as e:
        raise ReleaseVerificationError("release signature is not valid base64") from e
    keys = [base64.b64decode(k) for k in public_keys]
    if not any(ed25519_verify(k, manifest_bytes, signature) for k in keys):
        raise ReleaseVerificationError("release signature does not verify")

    try:
        manifest = json.loads(manifest_bytes)
    except ValueError as e:
        raise ReleaseVerificationError("release manifest is not valid JSON") from e
    if not isinstance(manifest, dict) or manifest.get("format") != 1:
        raise ReleaseVerificationError("unsupported release manifest format")
    # Binds the signature to one release, so an old signed manifest can't be
    # replayed under a newer folder name.
    if manifest.get("tag") != expected_tag:
        raise ReleaseVerificationError(f"manifest is for {manifest.get('tag')!r}, not {expected_tag!r}")
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise ReleaseVerificationError("release manifest has no file list")
    out: dict[str, ReleaseFile] = {}
    for name, entry in files.items():
        if not isinstance(entry, dict):
            raise ReleaseVerificationError(f"bad manifest entry for {name!r}")
        digest, size = entry.get("sha256"), entry.get("size")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or not isinstance(size, int)
            or size <= 0
        ):
            raise ReleaseVerificationError(f"bad manifest entry for {name!r}")
        out[name] = ReleaseFile(sha256=digest, size=size)
    return out


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_file(path: str, expected: ReleaseFile) -> None:
    """Raise unless the file at ``path`` has the manifest's size and SHA-256."""
    import os

    size = os.path.getsize(path)
    if size != expected.size:
        raise ReleaseVerificationError(f"size {size} does not match the manifest ({expected.size})")
    if sha256_file(path) != expected.sha256:
        raise ReleaseVerificationError("SHA-256 does not match the manifest")
