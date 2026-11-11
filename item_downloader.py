"""Baixa um item da fila (jogo base, update ou DLC), do link da postagem ao arquivo no disco.

Concentra o que o bot do Telegram e o CLI faziam cada um do seu jeito: escolher o engine
(1fichier-dl ou aria2c/curl), resolver o link direto no navegador, e pedir um link novo
só quando o servidor recusa o atual também para o curl (LinkExpiredError).
"""
import asyncio
import logging
from pathlib import Path
from typing import Callable, Optional

import config
import downloader
import fichier_downloader
import resolver
from downloader import mask_url

logger = logging.getLogger(__name__)

# Links diferentes tentados por item; cada novo link espera um pouco mais, pois refazer o
# Turnstile em sequência rápida pode agravar um bloqueio temporário do IP.
MAX_LINK_ATTEMPTS = 4
RE_RESOLVE_DELAY = 60  # segundos, multiplicado pelo número do link
RESOLVE_RETRY_DELAY = 3
ENGINE_ATTEMPTS = 3
ENGINE_RETRY_DELAY = 3

_PERMANENT_ERRORS = (
    "senha", "password", "incorrectpassword",
    "link indisponível", "link unavailable", "file not found",
)
_CONNECTION_ERRORS = (
    "servidor não encontrado", "server not found", "connection refused",
    "connection timed out", "dns", "name or service not known", "unreachable", "timeout",
)


class ItemDownloadError(RuntimeError):
    """Falha definitiva ao baixar o item (tentativas esgotadas ou erro sem solução)."""


def is_permanent_error(message: str) -> bool:
    """Erros que não adianta repetir no mesmo link (senha errada, link morto)."""
    return any(marker in message.lower() for marker in _PERMANENT_ERRORS)


def wants_fichier_engine(url: str) -> bool:
    return "1fichier" in url.lower() and config.FICHIER_DL_USE_ENGINE


def _cancelled(cancel_event: Optional[asyncio.Event]) -> bool:
    return cancel_event is not None and cancel_event.is_set()


async def _download_with_engine(
    url: str,
    output_dir: Path,
    item_name: str,
    password: Optional[str],
    progress_callback: Optional[Callable],
    cancel_event: Optional[asyncio.Event],
) -> Path:
    """Baixa com o engine do 1fichier-dl, repetindo só erros que podem ser passageiros."""
    last_error = "erro desconhecido"
    for attempt in range(1, ENGINE_ATTEMPTS + 1):
        if _cancelled(cancel_event):
            raise ItemDownloadError("cancelado pelo usuário")
        if attempt > 1:
            logger.info(f"Nova tentativa {attempt}/{ENGINE_ATTEMPTS} para {item_name} (1fichier-dl)")
            await asyncio.sleep(ENGINE_RETRY_DELAY)
        try:
            return await fichier_downloader.download_1fichier_file(
                url=url,
                output_dir=output_dir,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                # A senha do .env tem prioridade; senão vale a que a LLM escolheu para a versão.
                password=config.FICHIER_DL_PASSWORD or password or None,
                proxy=config.FICHIER_DL_PROXY or None,
                timeout=config.FICHIER_DL_TIMEOUT,
                overwrite=config.FICHIER_DL_OVERWRITE,
            )
        except asyncio.CancelledError:
            if _cancelled(cancel_event):
                raise ItemDownloadError("cancelado pelo usuário")
            raise
        except Exception as error:
            last_error = str(error)
            if is_permanent_error(last_error):
                logger.warning(f"Erro permanente em {item_name}; não adianta repetir: {last_error}")
                break
            if any(marker in last_error.lower() for marker in _CONNECTION_ERRORS):
                logger.warning(f"Servidor inacessível para {item_name}: {last_error}")
                break
            logger.warning(f"Falha no 1fichier-dl de {item_name} (tentativa {attempt}/{ENGINE_ATTEMPTS}): {last_error}")
    raise ItemDownloadError(last_error)


async def download_item(
    raw_url: str,
    output_dir: Path,
    *,
    item_name: str,
    password: Optional[str] = None,
    progress_callback: Optional[Callable] = None,
    cancel_event: Optional[asyncio.Event] = None,
    notify: Optional[Callable[[str], None]] = None,
) -> Path:
    """Baixa um item e devolve o caminho do arquivo; levanta ItemDownloadError se falhar.

    ``progress_callback(percent, speed, eta, downloaded, total, tool_name)`` pode ser
    síncrono ou assíncrono. ``notify`` recebe mensagens curtas para o usuário (CLI).
    """
    say = notify or (lambda message: None)

    if wants_fichier_engine(raw_url):
        say(f"📥 Baixando {item_name} com o engine 1fichier-dl...")
        return await _download_with_engine(raw_url, output_dir, item_name, password, progress_callback, cancel_event)

    last_error = "erro desconhecido"
    for link_idx in range(MAX_LINK_ATTEMPTS):
        if _cancelled(cancel_event):
            raise ItemDownloadError("cancelado pelo usuário")
        say(f"🔗 Resolvendo link de {item_name}" + (f" (link {link_idx + 1}/{MAX_LINK_ATTEMPTS})..." if link_idx else "..."))
        try:
            resolved = await resolver.resolve_download_url(raw_url)
        except resolver.ResolverHumanCheckError as error:
            # CAPTCHA/Turnstile: repetir não resolve sozinho.
            raise ItemDownloadError(f"verificação humana necessária: {error}") from error
        except Exception as error:
            last_error = f"resolução falhou: {error}"
            logger.error(f"Falha ao resolver o link de {item_name} (link {link_idx + 1}): {error}")
            await asyncio.sleep(RESOLVE_RETRY_DELAY)
            continue
        direct_url = resolved.url
        logger.info(f"URL direta resolvida (link {link_idx + 1}): {mask_url(direct_url)}")

        # Link resolvido para 1fichier (ex.: vindo de downloadgameps3): usa o engine.
        if wants_fichier_engine(direct_url):
            say(f"📥 Baixando {item_name} com o engine 1fichier-dl...")
            return await _download_with_engine(direct_url, output_dir, item_name, password, progress_callback, cancel_event)

        say(f"⬇️ Baixando {item_name} com aria2c...")
        try:
            return await downloader.download_file(
                url=direct_url,
                output_dir=output_dir,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                use_curl="1fichier" in direct_url.lower(),  # aria2c recebe 410/Gone no 1fichier
                cookies=resolved.cookies,
            )
        except asyncio.CancelledError:
            if _cancelled(cancel_event):
                raise ItemDownloadError("cancelado pelo usuário")
            raise
        except downloader.LinkExpiredError as error:
            last_error = str(error)
            logger.warning(f"Link {link_idx + 1} de {item_name} recusado: {error}")
            if link_idx == MAX_LINK_ATTEMPTS - 1:
                break
            if error.http_status in (403, 429) and link_idx >= 1:
                logger.warning(
                    f"Links novos seguem recusados (HTTP {error.http_status}): "
                    "possível bloqueio temporário do IP, não link expirado"
                )
            wait = RE_RESOLVE_DELAY * (link_idx + 1)
            say(f"⏳ Aguardando {wait}s antes de resolver um novo link...")
            await asyncio.sleep(wait)
        except Exception as error:
            # O downloader já esgotou aria2c, URL final e curl: repetir o mesmo não ajuda.
            raise ItemDownloadError(str(error)) from error

    raise ItemDownloadError(f"{last_error} (após {MAX_LINK_ATTEMPTS} links)")
