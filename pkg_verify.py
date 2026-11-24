"""Integrity verification of .pkg files before sending them to the PS4."""
import asyncio
import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Every PS4 .pkg starts with this header ("\x7fCNT").
PKG_MAGIC = b"\x7fCNT"
# Below that the file is certainly an error page or a truncated download.
MIN_PKG_SIZE = 1024 * 1024
# In-progress download markers (aria2c and 1fichier-dl).
_INCOMPLETE_SUFFIXES = (".aria2", ".unfinished")
_HASH_CHUNK = 8 * 1024 * 1024


class PkgVerificationError(Exception):
    """The .pkg did not pass verification and must not be sent to the PS4."""


@dataclass(frozen=True)
class PkgCheck:
    path: Path
    size: int
    sha256: Optional[str] = None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_pkg(
    path: Path,
    expected_sha256: Optional[str] = None,
    compute_sha256: bool = False,
) -> PkgCheck:
    """Checks whether the .pkg is intact and is actually a PS4 package.

    Verifies: existence, absence of in-progress download marker,
    minimum size and header. SHA-256 is only calculated if `expected_sha256`
    is provided (and then it must match) or if `compute_sha256` is true,
    because reading a package of tens of GB takes minutes.
    """
    path = Path(path)
    if not path.is_file():
        raise PkgVerificationError(f"{path.name}: file not found.")

    for suffix in _INCOMPLETE_SUFFIXES:
        if path.with_name(path.name + suffix).exists():
            raise PkgVerificationError(f"{path.name}: incomplete download ({path.name}{suffix} exists).")

    size = path.stat().st_size
    if size < MIN_PKG_SIZE:
        raise PkgVerificationError(f"{path.name}: file too small ({size} bytes) to be a .pkg.")

    with open(path, "rb") as fh:
        header = fh.read(len(PKG_MAGIC))
    if header != PKG_MAGIC:
        raise PkgVerificationError(f"{path.name}: invalid header (not a PS4 .pkg or is corrupted).")

    digest = None
    if expected_sha256 or compute_sha256:
        digest = _sha256(path)
        if expected_sha256 and digest != expected_sha256.strip().lower():
            raise PkgVerificationError(
                f"{path.name}: SHA-256 different from expected (got {digest})."
            )
        logger.info(f"SHA-256 of {path.name}: {digest}")

    return PkgCheck(path=path, size=size, sha256=digest)


async def verify_pkg_async(
    path: Path,
    expected_sha256: Optional[str] = None,
    compute_sha256: bool = False,
) -> PkgCheck:
    """Non-blocking version of `verify_pkg` (runs on a thread)."""
    return await asyncio.to_thread(verify_pkg, path, expected_sha256, compute_sha256)
