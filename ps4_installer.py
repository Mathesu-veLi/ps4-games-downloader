import asyncio
import logging
import os
import socket
import subprocess
from pathlib import Path
from typing import Callable, Optional

import config
import pkg_verify
import ps4_http_server
import ps4_rpi_client

logger = logging.getLogger(__name__)

# Headless DPI process handle (started once per installation batch).
_dpi_proc: Optional[subprocess.Popen] = None
_xvfb_proc: Optional[subprocess.Popen] = None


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


async def start_dpi_headless() -> bool:
    """
    Starts DirectPackageInstaller.Desktop headless using Xvfb.
    Keeps the process alive so it can serve PKG transfers on the DPI_PORT.
    Returns True when the DPI port is accepting connections.
    """
    global _dpi_proc, _xvfb_proc

    dpi_path = config.DIRECT_PACKAGE_INSTALLER_PATH
    if dpi_path is None:
        logger.error("DIRECT_PACKAGE_INSTALLER_PATH is not configured in .env.")
        return False
    if not dpi_path.exists():
        logger.error(f"DirectPackageInstaller executable not found at: {dpi_path}")
        return False

    # Start Xvfb virtual display
    try:
        _xvfb_proc = subprocess.Popen(
            ["Xvfb", ":99", "-screen", "0", "1024x768x24"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.sleep(1.0)
    except FileNotFoundError:
        logger.warning("Xvfb not found; running DPI without virtual display.")
        _xvfb_proc = None

    env = os.environ.copy()
    if _xvfb_proc:
        env["DISPLAY"] = ":99"

    # Launch DPI without a PKG so it stays open listening on DPI_PORT
    cmd = [
        str(dpi_path),
        "-Server", config.PC_IP,
        "-PS4", config.PS4_IP,
        "-Port", str(config.PS4_PORT),
        "-DPIPort", str(config.DPI_PORT),
    ]

    logger.info(f"Starting DirectPackageInstaller headless: {' '.join(cmd)}")
    _dpi_proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Wait for the DPI port to open
    for _ in range(30):
        await asyncio.sleep(0.5)
        try:
            with socket.create_connection((config.PC_IP, config.DPI_PORT), timeout=1.0):
                logger.info(f"DPI listening on {config.PC_IP}:{config.DPI_PORT}")
                return True
        except (ConnectionRefusedError, OSError):
            continue

    logger.warning("DPI did not start listening on port 8080 in time.")
    return False


async def stop_dpi_headless():
    """Stops DirectPackageInstaller and Xvfb started by start_dpi_headless()."""
    global _dpi_proc, _xvfb_proc

    if _dpi_proc:
        _dpi_proc.terminate()
        try:
            _dpi_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _dpi_proc.kill()
        _dpi_proc = None

    if _xvfb_proc:
        _xvfb_proc.terminate()
        try:
            _xvfb_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _xvfb_proc.kill()
        _xvfb_proc = None


async def is_pkg_installed_on_ps4(
    pkg_path: Path,
    pkg_url: str,
) -> bool | None:
    """
    Verifica se um .pkg já está instalado no PS4 via Remote PKG Installer.

    Usa o endpoint /api/is_exists do RPI. Retorna:
      - True  se o pacote já está instalado.
      - False se não está instalado.
      - None  se não foi possível consultar o PS4 (erro de rede/PS4 offline).
    """
    if not config.PS4_RPI_ENABLED:
        logger.debug("RPI disabled; skipping installed-check on PS4.")
        return None

    ps4_ip = config.PS4_IP
    if not ps4_ip:
        logger.error("PS4_IP is not configured in .env.")
        return None

    rpi_port = config.PS4_RPI_PORT
    return await ps4_rpi_client.is_pkg_installed(
        ps4_ip=ps4_ip,
        pkg_url=pkg_url,
        port=rpi_port,
    )


async def send_pkg_to_ps4_via_rpi(
    pkg_path: Path,
    progress_callback: Optional[
        Callable[[int, int, int, int, int], asyncio.Future | None]
    ] = None,
) -> bool:
    """
    Instala um .pkg no PS4 via Remote PKG Installer (RPI).

    O RPI roda no PS4 (porta 12801) e baixa o .pkg sozinho a partir de uma URL
    HTTP. Este PC hospeda o arquivo via servidor HTTP local (``ps4_http_server``)
    e envia a URL para o PS4 via cliente RPI (``ps4_rpi_client``).

    O ``progress_callback``, quando fornecido, é chamado a cada poll de progresso
    com ``(task_id, percent, transferred_bytes, total_bytes, eta_seconds)``,
    permitindo que o chamador (ex.: bot do Telegram) atualize a UI.

    Fluxo:
      1. Verifica a integridade do .pkg (pkg_verify).
      2. Sobe o servidor HTTP local servindo a pasta do .pkg.
      3. Monta a URL direta (http://<PC_IP>:<RPI_HTTP_PORT>/<arquivo>.pkg).
      4. Aguarda a porta do RPI abrir no PS4.
      5. Envia a URL para o PS4 (/api/install).
      6. (Opcional) Polls /api/get_task_progress até completar.
      7. (Opcional) Chama /api/exit para fechar o app no PS4.
    """

    pkg_path = Path(pkg_path).resolve()
    if not pkg_path.exists():
        raise FileNotFoundError(f"PKG file not found: {pkg_path}")

    # Verifica a integridade do .pkg antes de enviar.
    check = await pkg_verify.verify_pkg_async(pkg_path, compute_sha256=config.VERIFY_PKG_HASH)
    logger.info(f"{pkg_path.name} verified ({check.size} bytes)")

    ps4_ip = config.PS4_IP
    if not ps4_ip:
        logger.error("PS4_IP is not configured in .env.")
        return False

    http_port = config.RPI_HTTP_PORT
    rpi_port = config.PS4_RPI_PORT

    try:
        # Monta a URL direta do .pkg (inicia o servidor HTTP local se necessário).
        pkg_url = ps4_http_server.build_pkg_url(pkg_path, port=http_port)
        logger.info(f"Serving PKG via HTTP at {pkg_url}")

        # Fluxo completo de instalação via RPI (enviar URL + aguardar conclusão).
        success = await ps4_rpi_client.install_pkg_via_rpi(
            ps4_ip=ps4_ip,
            pkg_urls=[pkg_url],
            port=rpi_port,
            wait_for_completion=config.RPI_WAIT_FOR_COMPLETION,
            call_exit_on_finish=config.RPI_CALL_EXIT_ON_FINISH,
            progress_callback=progress_callback,
        )
        return success
    finally:
        # Desliga o servidor HTTP local após o uso.
        ps4_http_server.stop_http_server()


async def send_pkg_to_ps4(
    pkg_path: Path,
    headless: bool = True,
    progress_callback: Optional[
        Callable[[int, int, int, int, int], asyncio.Future | None]
    ] = None,
) -> bool:
    """
    Instala um .pkg no PS4.

    Quando ``config.PS4_RPI_ENABLED`` é True (padrão), usa o Remote PKG Installer
    (HTTP do PS4 para o PC), evitando o bin loader server do GoldHEN que fecha
    após uma conexão. Caso contrário, usa o DirectPackageInstaller.Desktop como
    antes (fallback).

    O ``progress_callback`` é usado apenas pelo caminho RPI e recebe
    ``(task_id, percent, transferred_bytes, total_bytes, eta_seconds)`` a cada
    poll de progresso.
    """
    if config.PS4_RPI_ENABLED:
        logger.info("Using Remote PKG Installer (RPI) for installation.")
        return await send_pkg_to_ps4_via_rpi(
            pkg_path, progress_callback=progress_callback
        )

    # Fluxo original via DirectPackageInstaller.Desktop.
    return await _send_pkg_to_ps4_dpi(pkg_path, headless=headless)


async def _send_pkg_to_ps4_dpi(pkg_path: Path, headless: bool = True) -> bool:
    """
    Sends a .pkg file to the PS4 using DirectPackageInstaller.Desktop via CLI.

    If headless=True (default), wraps the DPI process with Xvfb so it can run
    without a graphical display. Reuses an already-running headless DPI/Xvfb
    if start_dpi_headless() was called earlier.
    """
    global _xvfb_proc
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

    env = os.environ.copy()
    if headless:
        # Ensure a virtual display is available for the GUI .NET app
        if _xvfb_proc is None:
            try:
                xvfb = subprocess.Popen(
                    ["Xvfb", ":99", "-screen", "0", "1024x768x24"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                await asyncio.sleep(1.0)
                _xvfb_proc = xvfb
            except FileNotFoundError:
                logger.warning("Xvfb not found; running DPI without virtual display.")
        env["DISPLAY"] = ":99"

    logger.info(f"Triggering installation on PS4: {' '.join(cmd)}")

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env
    )

    stdout, _ = await process.communicate()
    output_str = stdout.decode("utf-8", errors="replace")
    logger.info(f"DirectPackageInstaller return: {output_str}")

    return process.returncode == 0


def sort_pkgs_for_installation(pkgs: list[Path]) -> list[Path]:
    """
    Ordena .pkgs para instalação na ordem recomendada:
    1. Jogo base (não contém 'update' nem 'dlc')
    2. Update (contém 'update')
    3. DLCs (contém 'dlc'), ordenados pelo número se houver (DLC 1, DLC 2, ...)
    """
    def _sort_key(pkg: Path) -> tuple[int, int, str]:
        name = pkg.name.lower()
        if "dlc" in name:
            # Extrai número do DLC para ordenação (DLC 1, DLC 2, etc.)
            import re
            match = re.search(r"dlc\s*(\d+)", name)
            dlc_num = int(match.group(1)) if match else 0
            return (2, dlc_num, name)
        if "update" in name:
            return (1, 0, name)
        # Jogo base
        return (0, 0, name)

    return sorted(pkgs, key=_sort_key)
