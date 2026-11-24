"""Cliente HTTP para o Remote PKG Installer rodando no PS4 (porta 12801).

O Remote PKG Installer (RPI) expõe uma API HTTP no PS4. Este módulo:

* aguarda a porta do RPI abrir no console;
* envia a URL direta do(s) .pkg para o PS4 baixar e instalar (/api/install);
* consulta o progresso da tarefa (/api/get_task_progress);
* controla tarefas (start/pause/resume/stop/unregister);
* encerra o app no PS4 quando terminar (/api/exit).

Endpoints descobertos por reverse engineering do dashboard web
(http://<PS4_IP>:12801/) da versão v3.58.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Optional

import httpx

import config

logger = logging.getLogger(__name__)

# --- Endpoints da API do Remote PKG Installer (confirmados via dashboard v3.58) ---
ENDPOINT_INSTALL = "/api/install"
ENDPOINT_PROGRESS = "/api/get_task_progress"
ENDPOINT_EXIT = "/api/exit"
ENDPOINT_TASK_ACTION = "/api/{action}_task"  # action in {start,pause,resume,stop,unregister}
ENDPOINT_IS_EXISTS = "/api/is_exists"

# Timeout para o handshake inicial (aguarda o PS4 abrir a porta 12801).
CONNECT_TIMEOUT = 5.0
# Timeout para requisições HTTP ao PS4.
REQUEST_TIMEOUT = 10.0
# Intervalo entre polls de progresso (segundos).
PROGRESS_POLL_INTERVAL = 5.0
# Tempo máximo total de espera pela instalação (segundos).
# Usa config.RPI_INSTALL_TOTAL_TIMEOUT se definido; padrão 3600s (1 hora).
INSTALL_TOTAL_TIMEOUT = config.RPI_INSTALL_TOTAL_TIMEOUT


class RPiClientError(RuntimeError):
    """Erro na comunicação com o Remote PKG Installer."""


async def _port_open(host: str, port: int, timeout: float = CONNECT_TIMEOUT) -> bool:
    """Verifica se uma porta TCP está aceitando conexões."""
    try:
        reader, writer = await asyncio.open_connection(host, port)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True
    except (ConnectionRefusedError, OSError, asyncio.TimeoutError):
        return False


async def wait_for_rpi(
    ps4_ip: str,
    port: int = 12801,
    max_attempts: int = 30,
    interval: float = 1.0,
) -> bool:
    """Aguarda a porta do Remote PKG Installer abrir no PS4.

    Retorna True quando a porta responde; False se exceder o número de tentativas.
    """
    for attempt in range(1, max_attempts + 1):
        if await _port_open(ps4_ip, port):
            logger.info(
                "Remote PKG Installer port %s:%s is open (attempt %d).",
                ps4_ip,
                port,
                attempt,
            )
            return True
        logger.debug(
            "Port %s:%s not open yet (attempt %d/%d).",
            ps4_ip,
            port,
            attempt,
            max_attempts,
        )
        await asyncio.sleep(interval)
    logger.warning(
        "Remote PKG Installer port %s:%s never opened after %d attempts.",
        ps4_ip,
        port,
        max_attempts,
    )
    return False


async def _api_post(
    ps4_ip: str,
    endpoint: str,
    payload: dict[str, Any],
    port: int = 12801,
    timeout: float = REQUEST_TIMEOUT,
) -> dict[str, Any] | None:
    """Faz um POST JSON para a API do RPI e retorna o JSON decodido."""
    url = f"http://{ps4_ip}:{port}{endpoint}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await client.post(url, json=payload)
        except httpx.RequestError as exc:
            logger.error("Failed to contact PS4 RPI at %s: %s", url, exc)
            raise RPiClientError(f"Cannot reach PS4 RPI at {url}: {exc}") from exc

    if resp.status_code not in (200, 202):
        logger.error("RPI request to %s returned HTTP %s", url, resp.status_code)
        return None

    try:
        return resp.json()
    except ValueError as exc:
        logger.warning("RPI response is not valid JSON from %s: %s", url, exc)
        return None


async def is_pkg_installed(
    ps4_ip: str,
    pkg_url: str,
    port: int = 12801,
    timeout: float = REQUEST_TIMEOUT,
) -> bool | None:
    """
    Verifica se um .pkg já está instalado no PS4.

    Endpoint: POST <ps4_ip>:<port>/api/is_exists  com body {"url": "<pkg_url>"}

    Retorna:
      - True  se o pacote já está instalado no PS4.
      - False se não está instalado.
      - None  em caso de erro de comunicação com o PS4.
    """
    payload = {"url": pkg_url}
    logger.info("Checking if PKG is already installed on PS4: %s", pkg_url)
    data = await _api_post(ps4_ip, ENDPOINT_IS_EXISTS, payload, port=port, timeout=timeout)
    if data is None:
        return None
    status = data.get("status")
    exists = data.get("exists")
    if status == "success":
        logger.info(
            "PKG install check on PS4: exists=%s (data=%s)",
            exists,
            data,
        )
        return bool(exists)
    logger.warning("RPI is_exists request returned unexpected status: %s", status)
    return None


async def send_install_url(
    ps4_ip: str,
    pkg_urls: list[str],
    port: int = 12801,
    timeout: float = REQUEST_TIMEOUT,
) -> int | None:
    """Envia a(s) URL(ens) do .pkg para o PS4 iniciar a instalação.

    Endpoint: POST <ps4_ip>:<port>/api/install  com body
    {"type":"direct","packages":[url1, url2, ...]}

    Retorna o task_id atribuído pelo PS4, ou None em caso de falha.
    """
    payload = {"type": "direct", "packages": pkg_urls}
    logger.info("Sending install URL(s) to PS4: %s", pkg_urls)

    data = await _api_post(ps4_ip, ENDPOINT_INSTALL, payload, port=port, timeout=timeout)
    if data is None:
        return None

    task_id = data.get("task_id")
    title = data.get("title")
    if task_id is not None:
        logger.info(
            "RPI accepted install request: task #%s (%s)", task_id, title
        )
        return task_id

    if data.get("status") == "success":
        logger.info("Package already installed on PS4.")
        return -1  # sentinel: já instalado

    logger.error("RPI install request failed: %s", data)
    return None


async def get_task_progress(
    ps4_ip: str,
    task_id: int,
    port: int = 12801,
    timeout: float = REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """Consulta o progresso de uma tarefa de instalação no PS4.

    Endpoint: POST <ps4_ip>:<port>/api/get_task_progress  com body {"task_id": N}
    Retorna um dicionário com progress_percent, transferred_bytes, total, rest_sec, error, etc.
    """
    data = await _api_post(
        ps4_ip, ENDPOINT_PROGRESS, {"task_id": task_id}, port=port, timeout=timeout
    )
    if data is None:
        return {}
    return data


async def task_action(
    ps4_ip: str,
    action: str,
    task_id: int,
    port: int = 12801,
    timeout: float = REQUEST_TIMEOUT,
) -> bool:
    """Executa uma ação numa tarefa: start, pause, resume, stop ou unregister."""
    endpoint = ENDPOINT_TASK_ACTION.format(action=action)
    data = await _api_post(
        ps4_ip, endpoint, {"task_id": task_id}, port=port, timeout=timeout
    )
    if data is None:
        return False
    return data.get("status") == "success"


async def exit_app(
    ps4_ip: str,
    port: int = 12801,
    timeout: float = REQUEST_TIMEOUT,
) -> bool:
    """Solicita encerramento limpo do Remote PKG Installer no PS4.

    Endpoint: POST <ps4_ip>:<port>/api/exit  com body {}
    """
    data = await _api_post(ps4_ip, ENDPOINT_EXIT, {}, port=port, timeout=timeout)
    if data is None:
        return False
    return data.get("status") == "success"


async def install_pkg_via_rpi(
    ps4_ip: str,
    pkg_urls: list[str],
    port: int = 12801,
    wait_for_completion: bool = True,
    poll_interval: float = PROGRESS_POLL_INTERVAL,
    total_timeout: float = INSTALL_TOTAL_TIMEOUT,
    call_exit_on_finish: bool = False,
    progress_callback: Optional[
        Callable[[int, int, int, int, int], asyncio.Future | None]
    ] = None,
) -> bool:
    """Fluxo completo de instalação via Remote PKG Installer.

    1. Aguarda a porta do RPI abrir no PS4.
    2. Envia a(s) URL(ens) do .pkg para iniciar a instalação.
    3. (Opcional) Polls /api/get_task_progress até 100% ou timeout.
    4. (Opcional) Chama /api/exit para fechar o app no PS4.

    O ``progress_callback``, quando fornecido, é chamado a cada poll com
    ``(task_id, percent, transferred_bytes, total_bytes, eta_seconds)``,
    permitindo que o chamador (ex.: bot do Telegram) atualize a UI.

    Retorna True se a instalação foi aceita (e completou, quando wait_for_completion=True).
    """
    if not await wait_for_rpi(ps4_ip, port):
        return False

    task_id = await send_install_url(ps4_ip, pkg_urls, port=port)
    if task_id is None:
        return False
    if task_id == -1:
        logger.info("Package already installed on PS4; nothing to do.")
        return True

    if not wait_for_completion:
        logger.info("Install URL accepted (task #%s); not waiting for completion.", task_id)
        return True

    logger.info(
        "Waiting for installation task #%s to complete (polling every %.0fs)...",
        task_id,
        poll_interval,
    )
    deadline = asyncio.get_event_loop().time() + total_timeout
    last_logged_percent: Optional[int] = None
    milestone_percents = {0, 25, 50, 75, 100}
    while True:
        try:
            progress = await get_task_progress(ps4_ip, task_id, port=port)
        except RPiClientError:
            if asyncio.get_event_loop().time() >= deadline:
                logger.error("Timed out waiting for install progress.")
                return False
            await asyncio.sleep(poll_interval)
            continue

        status = progress.get("status")
        if status != "success":
            logger.warning("Task #%s not found or PS4 not responding.", task_id)
            if asyncio.get_event_loop().time() >= deadline:
                return False
            await asyncio.sleep(poll_interval)
            continue

        percent = progress.get("progress_percent", 0)
        transferred = progress.get("transferred_bytes", 0)
        total = progress.get("total") or progress.get("length_total") or 0
        eta = progress.get("rest_sec", 0)
        error = progress.get("error")

        # Log apenas nos marcos (0, 25, 50, 75, 100) ou quando houver salto
        # de mais de 25 pontos percentuais desde o último log, para não poluir.
        should_log = (
            last_logged_percent is None
            or percent >= 100
            or percent in milestone_percents
            or (percent // 25) > (last_logged_percent // 25)
        )
        if should_log:
            logger.info(
                "Install progress task #%s: %s%% (%s/%s bytes, ETA %ss)",
                task_id,
                percent,
                transferred,
                total,
                eta,
            )
            last_logged_percent = percent

        # Notifica o chamador sobre o progresso (ex.: atualizar mensagem do Telegram).
        if progress_callback is not None:
            try:
                cb_res = progress_callback(task_id, percent, transferred, total, eta)
                if asyncio.iscoroutine(cb_res):
                    await cb_res
            except Exception as e:  # noqa: BLE001
                logger.warning("Error in install progress callback: %s", e)

        if error:
            logger.error(
                "Installation task #%s stopped at %s%%: %s",
                task_id,
                percent,
                error,
            )
            return False

        if percent >= 100:
            logger.info("Installation task #%s completed on PS4 (100%%).", task_id)
            if call_exit_on_finish:
                await exit_app(ps4_ip, port=port)
            return True

        if asyncio.get_event_loop().time() >= deadline:
            logger.error(
                "Installation task #%s did not complete within %.0fs.",
                task_id,
                total_timeout,
            )
            return False

        await asyncio.sleep(poll_interval)
