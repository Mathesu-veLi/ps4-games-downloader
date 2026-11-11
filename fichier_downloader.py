"""
Integração com o 1fichier-dl-cli (https://github.com/Mathesu-veLi/1fichier-dl.git)
para baixar arquivos de 1fichier sem depender da automação de navegador (Kitsune/Zen).

Usa o engine headless (core.download.engine.Downloader) do 1fichier-dl-cli, que
resolve o link compartilhado para a URL direta temporária e faz a transferência
via requests em um único passo. Suporta senha, proxy, retry automático e resume
de downloads interrompidos (.unfinished).

O clone do 1fichier-dl-cli deve estar em ~/Projects/1fichier-dl-cli (já clonado).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import Callable, Optional

import config

logger = logging.getLogger(__name__)

_engine = None


def _load_engine():
    """Importa o engine do 1fichier-dl-cli só na primeira necessidade.

    O clone é opcional: sem ele falham apenas os downloads via 1fichier-dl (com uma
    mensagem clara); o resto do pipeline continua funcionando.
    """
    global _engine
    if _engine is not None:
        return _engine
    cli_dir = str(config.FICHIER_DL_CLI_DIR)
    if not os.path.isdir(cli_dir):
        raise RuntimeError(
            f"O clone do 1fichier-dl-cli não foi encontrado em '{cli_dir}'. "
            "Clone o repositório primeiro:\n"
            f"  git clone https://github.com/Mathesu-veLi/1fichier-dl.git {cli_dir}"
        )
    if cli_dir not in sys.path:
        sys.path.insert(0, cli_dir)
    import core.download.engine as engine  # type: ignore[import-not-found]

    _engine = engine
    return engine


class _ProgressAdapter:
    """Adapta o reporter do 1fichier-dl ao progress_callback do pipeline.

    O callback recebe (percent, speed, eta, downloaded, total, tool_name),
    igual ao usado pelo downloader.py (aria2c/curl).
    """

    def __init__(
        self,
        callback: Optional[Callable],
        item_name: str = "",
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        self.callback = callback
        self.item_name = item_name
        self.loop = loop
        self.pending: list = []  # callbacks assíncronos agendados no loop do bot
        self._last_update = 0.0

    def on_status(self, message: str) -> None:
        logger.info("[1fichier-dl] %s: %s", self.item_name, message)

    def on_progress(self, downloaded: int, total: int, speed: float) -> None:
        if not self.callback:
            return
        now = time.monotonic()
        is_done = total and downloaded >= total
        # Throttle: no máximo a cada 3s, exceto quando termina
        if not is_done and (now - self._last_update) < 3.0:
            return
        self._last_update = now

        # Import tardio: o downloader.py importa este módulo.
        from downloader import format_eta, format_size

        percent = int(100 * downloaded / total) if total else 0
        speed_txt = format_size(speed) if speed else "--"
        eta = format_eta((total - downloaded) / speed) if total and speed > 0 else "--"

        try:
            outcome = self.callback(
                percent, speed_txt, eta, format_size(downloaded), format_size(total) if total else "--", "1fichier-dl"
            )
            # O engine roda numa thread; o callback do bot é assíncrono e precisa rodar no loop.
            if asyncio.iscoroutine(outcome) and self.loop is not None:
                self.pending.append(asyncio.run_coroutine_threadsafe(outcome, self.loop))
        except Exception as exc:  # pragma: no cover - callback não deve quebrar o download
            logger.warning("Erro no callback de progresso (1fichier-dl): %s", exc)

    def on_complete(self, result) -> None:
        logger.info(
            "[1fichier-dl] concluído: %s (%s bytes) em %.1fs",
            result.path, result.size, result.elapsed,
        )


def _make_reporter(engine, callback: Optional[Callable], item_name: str, loop):
    """Cria o reporter herdando de DownloadReporter, que só existe depois do import tardio."""

    class _Reporter(_ProgressAdapter, engine.DownloadReporter):
        pass

    return _Reporter(callback, item_name, loop)


async def download_1fichier_file(
    url: str,
    output_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
    progress_callback: Optional[Callable] = None,
    cancel_event: Optional[asyncio.Event] = None,
    password: Optional[str] = None,
    proxy: Optional[str] = None,
    timeout: int = 60,
    overwrite: bool = False,
) -> Path:
    """
    Baixa um arquivo de 1fichier usando o engine do 1fichier-dl-cli.

    O engine resolve o link compartilhado para a URL direta temporária e faz a
    transferência em um único passo, sem precisar de navegador (Kitsune/Zen).
    Suporta senha, proxy, retry automático e resume de downloads interrompidos.

    Retorna o Path do arquivo baixado.
    """
    engine = _load_engine()
    target_dir = output_dir or Path.cwd() / "downloads"
    target_dir.mkdir(parents=True, exist_ok=True)

    item_name = custom_filename or Path(url).name or "arquivo"

    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("Download cancelado antes de iniciar")

    loop = asyncio.get_running_loop()
    reporter = _make_reporter(engine, progress_callback, item_name, loop)

    downloader = engine.Downloader(
        output_dir=str(target_dir),
        timeout=timeout,
        reporter=reporter,
        password=password,
        proxy=proxy,
        overwrite=overwrite,
        aria2c=True,  # backend aria2c: múltiplas conexões, suporte a resume (.unfinished)
        aria2c_path="aria2c",
        aria2c_connections=config.ARIA2C_MAX_CONNECTIONS,
    )

    # Downloader.download é síncrono/bloqueante → executa no executor de threads
    def _run():
        return downloader.download(url, filename=custom_filename)

    try:
        result = await loop.run_in_executor(None, _run)
        # Garante que as últimas atualizações de progresso foram entregues antes de seguir.
        await asyncio.gather(*(asyncio.wrap_future(f) for f in reporter.pending), return_exceptions=True)
    except asyncio.CancelledError:
        raise
    except engine.PasswordRequired as exc:
        raise RuntimeError(f"Arquivo 1fichier protegido por senha: {exc}") from exc
    except engine.IncorrectPassword as exc:
        raise RuntimeError(f"Senha incorreta para o arquivo 1fichier: {exc}") from exc
    except engine.RateLimited as exc:
        raise RuntimeError(f"1fichier está rate-limitando esta conexão: {exc}") from exc
    except engine.LinkUnavailable as exc:
        raise RuntimeError(f"Link 1fichier indisponível: {exc}") from exc
    except engine.DestinationExists as exc:
        # Arquivo já está completo → retorna o caminho existente
        logger.info("[1fichier-dl] arquivo já existe: %s", exc)
        existing_text = str(exc)
        existing = Path(existing_text.split(" ", 1)[0]) if " " in existing_text else None
        if existing and existing.exists():
            return existing
        return target_dir / (custom_filename or Path(url).name)
    except engine.DownloadError as exc:
        raise RuntimeError(f"Falha no 1fichier-dl: {exc}") from exc

    if cancel_event is not None and cancel_event.is_set():
        try:
            downloaded_path = Path(result.path)
            if downloaded_path.exists():
                downloaded_path.unlink()
        except Exception:
            pass
        raise asyncio.CancelledError("Download cancelado pelo usuário")

    return Path(result.path)


async def resolve_1fichier_direct_link(
    url: str,
    timeout: int = 30,
    password: Optional[str] = None,
    proxy: Optional[str] = None,
) -> str:
    """
    Resolve um link compartilhado do 1fichier para a URL direta de download,
    sem baixar o arquivo.

    Útil quando se quer manter o aria2c/curl para a transferência. Note que o
    link direto do 1fichier expira rapidamente, então deve ser usado imediatamente.
    """
    engine = _load_engine()
    url = engine.normalize_link(url)

    class _SilentReporter(engine.DownloadReporter):
        def on_status(self, message: str) -> None:  # pragma: no cover - apenas log
            logger.debug("[1fichier-dl resolve] %s", message)

        def on_progress(self, downloaded: int, total: int, speed: float) -> None:
            pass

        def on_complete(self, result) -> None:
            pass

    downloader = engine.Downloader(
        output_dir=".",
        timeout=timeout,
        reporter=_SilentReporter(),
        password=password,
        proxy=proxy,
        overwrite=False,
        aria2c=False,
    )

    # _prepare resolve as informações do arquivo e o link direto temporário,
    # sem efetuar a transferência.
    _, _, direct_link, _ = downloader._prepare(url)
    return direct_link
