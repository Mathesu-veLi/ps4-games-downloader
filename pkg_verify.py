"""Verificação de integridade de arquivos .pkg antes de enviá-los ao PS4."""
import asyncio
import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Todo .pkg de PS4 começa com este cabeçalho ("\x7fCNT").
PKG_MAGIC = b"\x7fCNT"
# Abaixo disso o arquivo é certamente uma página de erro ou um download truncado.
MIN_PKG_SIZE = 1024 * 1024
# Marcadores de download em andamento (aria2c e 1fichier-dl).
_INCOMPLETE_SUFFIXES = (".aria2", ".unfinished")
_HASH_CHUNK = 8 * 1024 * 1024


class PkgVerificationError(Exception):
    """O .pkg não passou na verificação e não deve ser enviado ao PS4."""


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
    """Confere se o .pkg está inteiro e é de fato um pacote de PS4.

    Verifica: existência, ausência de marcador de download em andamento,
    tamanho mínimo e cabeçalho. O SHA-256 só é calculado se `expected_sha256`
    for informado (e então precisa bater) ou se `compute_sha256` for verdadeiro,
    porque ler um pacote de dezenas de GB leva minutos.
    """
    path = Path(path)
    if not path.is_file():
        raise PkgVerificationError(f"{path.name}: arquivo não encontrado.")

    for suffix in _INCOMPLETE_SUFFIXES:
        if path.with_name(path.name + suffix).exists():
            raise PkgVerificationError(f"{path.name}: download incompleto (existe {path.name}{suffix}).")

    size = path.stat().st_size
    if size < MIN_PKG_SIZE:
        raise PkgVerificationError(f"{path.name}: arquivo pequeno demais ({size} bytes) para ser um .pkg.")

    with open(path, "rb") as fh:
        header = fh.read(len(PKG_MAGIC))
    if header != PKG_MAGIC:
        raise PkgVerificationError(f"{path.name}: cabeçalho inválido (não é um .pkg de PS4 ou está corrompido).")

    digest = None
    if expected_sha256 or compute_sha256:
        digest = _sha256(path)
        if expected_sha256 and digest != expected_sha256.strip().lower():
            raise PkgVerificationError(
                f"{path.name}: SHA-256 diferente do esperado (obtido {digest})."
            )
        logger.info(f"SHA-256 de {path.name}: {digest}")

    return PkgCheck(path=path, size=size, sha256=digest)


async def verify_pkg_async(
    path: Path,
    expected_sha256: Optional[str] = None,
    compute_sha256: bool = False,
) -> PkgCheck:
    """Versão não bloqueante de `verify_pkg` (roda em uma thread)."""
    return await asyncio.to_thread(verify_pkg, path, expected_sha256, compute_sha256)
