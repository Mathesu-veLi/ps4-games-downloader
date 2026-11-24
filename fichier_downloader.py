"""
Integration with 1fichier-dl-cli (https://github.com/Mathesu-veLi/1fichier-dl.git)
to download files from 1fichier without relying on browser automation.

Uses the headless engine (core.download.engine.Downloader) of 1fichier-dl-cli, which
resolves the shared link to the temporary direct URL and performs the transfer
via requests in a single step. Supports password, proxy, automatic retry and resume
of interrupted downloads (.unfinished).

The 1fichier-dl-cli clone must be in ~/Projects/1fichier-dl-cli (already cloned).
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
    """Imports the 1fichier-dl-cli engine only on first need.

    The clone is optional: without it only 1fichier-dl downloads fail (with a
    clear message); the rest of the pipeline keeps working.
    """
    global _engine
    if _engine is not None:
        return _engine
    cli_dir = str(config.FICHIER_DL_CLI_DIR)
    if not os.path.isdir(cli_dir):
        raise RuntimeError(
            f"The 1fichier-dl-cli clone was not found in '{cli_dir}'. "
            "Clone the repository first:\n"
            f"  git clone https://github.com/Mathesu-veLi/1fichier-dl.git {cli_dir}"
        )
    if cli_dir not in sys.path:
        sys.path.insert(0, cli_dir)
    import core.download.engine as engine  # type: ignore[import-not-found]

    _engine = engine
    return engine


class _ProgressAdapter:
    """Adapts the 1fichier-dl reporter to the pipeline's progress_callback.

    The callback receives (percent, speed, eta, downloaded, total, tool_name),
    the same as used by downloader.py (aria2c/curl).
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
        self.pending: list = []  # asynchronous callbacks scheduled on the bot's loop
        self._last_update = 0.0

    def on_status(self, message: str) -> None:
        logger.info("[1fichier-dl] %s: %s", self.item_name, message)

    def on_progress(self, downloaded: int, total: int, speed: float) -> None:
        if not self.callback:
            return
        now = time.monotonic()
        is_done = total and downloaded >= total
        # Throttle: at most every 3s, except when finishing
        if not is_done and (now - self._last_update) < 3.0:
            return
        self._last_update = now

        # Late import: downloader.py imports this module.
        from downloader import format_eta, format_size

        percent = int(100 * downloaded / total) if total else 0
        speed_txt = format_size(speed) if speed else "--"
        eta = format_eta((total - downloaded) / speed) if total and speed > 0 else "--"

        try:
            outcome = self.callback(
                percent, speed_txt, eta, format_size(downloaded), format_size(total) if total else "--", "1fichier-dl"
            )
            # The engine runs on a thread; the bot's callback is asynchronous and needs to run on the loop.
            if asyncio.iscoroutine(outcome) and self.loop is not None:
                self.pending.append(asyncio.run_coroutine_threadsafe(outcome, self.loop))
        except Exception as exc:  # pragma: no cover - callback must not break the download
            logger.warning("Error in progress callback (1fichier-dl): %s", exc)

    def on_complete(self, result) -> None:
        logger.info(
            "[1fichier-dl] completed: %s (%s bytes) in %.1fs",
            result.path, result.size, result.elapsed,
        )


def _make_reporter(engine, callback: Optional[Callable], item_name: str, loop):
    """Creates the reporter inheriting from DownloadReporter, which only exists after the late import."""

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
    Downloads a file from 1fichier using the 1fichier-dl-cli engine.

    The engine resolves the shared link to the temporary direct URL and performs the
    transfer in a single step, without needing a browser.
    Supports password, proxy, automatic retry and resume of interrupted downloads.

    Returns the Path of the downloaded file.
    """
    engine = _load_engine()
    target_dir = output_dir or Path.cwd() / "downloads"
    target_dir.mkdir(parents=True, exist_ok=True)

    item_name = custom_filename or Path(url).name or "file"

    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("Download canceled before starting")

    loop = asyncio.get_running_loop()
    reporter = _make_reporter(engine, progress_callback, item_name, loop)

    downloader = engine.Downloader(
        output_dir=str(target_dir),
        timeout=timeout,
        reporter=reporter,
        password=password,
        proxy=proxy,
        overwrite=overwrite,
        aria2c=True,  # aria2c backend: multiple connections, resume support (.unfinished)
        aria2c_path="aria2c",
        aria2c_connections=config.ARIA2C_MAX_CONNECTIONS,
    )

    # Downloader.download is synchronous/blocking → runs on the thread executor
    def _run():
        return downloader.download(url, filename=custom_filename)

    try:
        result = await loop.run_in_executor(None, _run)
        # Ensure the last progress updates were delivered before proceeding.
        await asyncio.gather(*(asyncio.wrap_future(f) for f in reporter.pending), return_exceptions=True)
    except asyncio.CancelledError:
        raise
    except engine.PasswordRequired as exc:
        raise RuntimeError(f"1fichier file password protected: {exc}") from exc
    except engine.IncorrectPassword as exc:
        raise RuntimeError(f"Incorrect password for 1fichier file: {exc}") from exc
    except engine.RateLimited as exc:
        raise RuntimeError(f"1fichier is rate-limiting this connection: {exc}") from exc
    except engine.LinkUnavailable as exc:
        raise RuntimeError(f"1fichier link unavailable: {exc}") from exc
    except engine.DestinationExists as exc:
        # File already complete → returns the existing path
        logger.info("[1fichier-dl] file already exists: %s", exc)
        existing_text = str(exc)
        existing = Path(existing_text.split(" ", 1)[0]) if " " in existing_text else None
        if existing and existing.exists():
            return existing
        return target_dir / (custom_filename or Path(url).name)
    except engine.DownloadError as exc:
        raise RuntimeError(f"Failure in 1fichier-dl: {exc}") from exc

    if cancel_event is not None and cancel_event.is_set():
        try:
            downloaded_path = Path(result.path)
            if downloaded_path.exists():
                downloaded_path.unlink()
        except Exception:
            pass
        raise asyncio.CancelledError("Download canceled by the user")

    return Path(result.path)


async def resolve_1fichier_direct_link(
    url: str,
    timeout: int = 30,
    password: Optional[str] = None,
    proxy: Optional[str] = None,
) -> str:
    """
    Resolves a shared 1fichier link to the download direct URL,
    without downloading the file.

    Useful when wanting to keep aria2c/curl for the transfer. Note that the
    1fichier direct link expires quickly, so it must be used immediately.
    """
    engine = _load_engine()
    url = engine.normalize_link(url)

    class _SilentReporter(engine.DownloadReporter):
        def on_status(self, message: str) -> None:  # pragma: no cover - just log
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

    # _prepare resolves file information and the temporary direct link,
    # without performing the transfer.
    _, _, direct_link, _ = downloader._prepare(url)
    return direct_link
