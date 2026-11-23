import asyncio
import logging
import socket
from pathlib import Path
from typing import Optional

import config
import pkg_verify

logger = logging.getLogger(__name__)


def is_ps4_online(host: Optional[str] = None, port: Optional[int] = None, timeout: float = 2.0) -> bool:
    """
    Verifica se o PS4 está ligado e acessível na rede local via socket TCP.
    """
    target_host = host or config.PS4_IP
    target_port = port or config.PS4_PORT
    if not target_host:
        logger.warning("PS4_IP não está configurado no .env.")
        return False

    logger.debug(f"Verificando PS4 em {target_host}:{target_port}...")

    # Testa primeiro na porta do binloader/rpi
    try:
        with socket.create_connection((target_host, target_port), timeout=timeout):
            logger.info(f"PS4 online em {target_host}:{target_port}.")
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        pass

    # Fallback: testa ping simples de ICMP
    try:
        import subprocess
        res = subprocess.run(["ping", "-c", "1", "-W", "1", target_host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        online = res.returncode == 0
        logger.info(
            f"PS4 {'responde ao ping' if online else 'não responde'} "
            f"(porta {target_port} indisponível)."
        )
        return online
    except Exception:
        return False


async def send_pkg_to_ps4(pkg_path: Path) -> bool:
    """
    Envia um arquivo .pkg para o PS4 usando o DirectPackageInstaller.Desktop via CLI.
    """
    pkg_path = Path(pkg_path).resolve()
    if not pkg_path.exists():
        raise FileNotFoundError(f"Arquivo PKG não encontrado: {pkg_path}")

    # Garante que o .pkg está inteiro antes de gastar tempo enviando ao console
    check = await pkg_verify.verify_pkg_async(pkg_path, compute_sha256=config.VERIFY_PKG_HASH)
    logger.info(f"{pkg_path.name} verificado ({check.size} bytes)")

    dpi_path = config.DIRECT_PACKAGE_INSTALLER_PATH
    if dpi_path is None:
        raise FileNotFoundError("DIRECT_PACKAGE_INSTALLER_PATH não está configurado no .env.")
    if not dpi_path.exists():
        raise FileNotFoundError(f"Executável do DirectPackageInstaller não encontrado em: {dpi_path}")

    cmd = [
        str(dpi_path),
        "-Server", config.PC_IP,
        "-PS4", config.PS4_IP,
        "-Port", str(config.PS4_PORT),
        "-DPIPort", str(config.DPI_PORT),
        "-Proxy", str(pkg_path)
    ]

    logger.info(f"Disparando instalação no PS4: {' '.join(cmd)}")

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    stdout, _ = await process.communicate()
    output_str = stdout.decode("utf-8", errors="replace")
    logger.info(f"Retorno do DirectPackageInstaller: {output_str}")

    return process.returncode == 0
