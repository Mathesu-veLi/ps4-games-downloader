import asyncio
import socket
import logging
from pathlib import Path
from typing import List, Optional
from config import (
    DIRECT_PACKAGE_INSTALLER_PATH,
    PS4_IP,
    PC_IP,
    PS4_PORT,
    DPI_PORT
)

logger = logging.getLogger(__name__)


def is_ps4_online(host: Optional[str] = None, port: Optional[int] = None, timeout: float = 2.0) -> bool:
    """
    Verifica se o PS4 está ligado e acessível na rede local via socket TCP.
    """
    target_host = host or PS4_IP
    target_port = port or PS4_PORT
    
    # Testa primeiro na porta do binloader/rpi
    try:
        with socket.create_connection((target_host, target_port), timeout=timeout):
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        pass

    # Fallback: testa ping simples de ICMP
    try:
        import subprocess
        res = subprocess.run(["ping", "-c", "1", "-W", "1", target_host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return res.returncode == 0
    except Exception:
        return False


async def send_pkg_to_ps4(pkg_path: Path) -> bool:
    """
    Envia um arquivo .pkg para o PS4 usando o DirectPackageInstaller.Desktop via CLI.
    """
    pkg_path = Path(pkg_path).resolve()
    if not pkg_path.exists():
        raise FileNotFoundError(f"Arquivo PKG não encontrado: {pkg_path}")

    if not DIRECT_PACKAGE_INSTALLER_PATH.exists():
        raise FileNotFoundError(f"Executável do DirectPackageInstaller não encontrado em: {DIRECT_PACKAGE_INSTALLER_PATH}")

    cmd = [
        str(DIRECT_PACKAGE_INSTALLER_PATH),
        "-Server", PC_IP,
        "-PS4", PS4_IP,
        "-Port", str(PS4_PORT),
        "-DPIPort", str(DPI_PORT),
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
