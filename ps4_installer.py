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
    Checks if the PS4 is on and accessible on the local network via TCP socket.
    """
    target_host = host or config.PS4_IP
    target_port = port or config.PS4_PORT
    if not target_host:
        logger.warning("PS4_IP is not configured in .env.")
        return False

    logger.debug(f"Checking PS4 at {target_host}:{target_port}...")

    # Tests first on the binloader/rpi port
    try:
        with socket.create_connection((target_host, target_port), timeout=timeout):
            logger.info(f"PS4 online at {target_host}:{target_port}.")
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        pass

    # Fallback: tests simple ICMP ping
    try:
        import subprocess
        res = subprocess.run(["ping", "-c", "1", "-W", "1", target_host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        online = res.returncode == 0
        logger.info(
            f"PS4 {'responds to ping' if online else 'does not respond'} "
            f"(port {target_port} unavailable)."
        )
        return online
    except Exception:
        return False


async def send_pkg_to_ps4(pkg_path: Path) -> bool:
    """
    Sends a .pkg file to the PS4 using DirectPackageInstaller.Desktop via CLI.
    """
    pkg_path = Path(pkg_path).resolve()
    if not pkg_path.exists():
        raise FileNotFoundError(f"PKG file not found: {pkg_path}")

    # Ensures the .pkg is complete before wasting time sending to the console
    check = await pkg_verify.verify_pkg_async(pkg_path, compute_sha256=config.VERIFY_PKG_HASH)
    logger.info(f"{pkg_path.name} verified ({check.size} bytes)")

    dpi_path = config.DIRECT_PACKAGE_INSTALLER_PATH
    if dpi_path is None:
        raise FileNotFoundError("DIRECT_PACKAGE_INSTALLER_PATH is not configured in .env.")
    if not dpi_path.exists():
        raise FileNotFoundError(f"DirectPackageInstaller executable not found at: {dpi_path}")

    cmd = [
        str(dpi_path),
        "-Server", config.PC_IP,
        "-PS4", config.PS4_IP,
        "-Port", str(config.PS4_PORT),
        "-DPIPort", str(config.DPI_PORT),
        "-Proxy", str(pkg_path)
    ]

    logger.info(f"Triggering installation on PS4: {' '.join(cmd)}")

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    stdout, _ = await process.communicate()
    output_str = stdout.decode("utf-8", errors="replace")
    logger.info(f"DirectPackageInstaller return: {output_str}")

    return process.returncode == 0
