"""Downloads an item from the queue (base game, update, or DLC), from the post link to the file on disk.

Combines what the Telegram bot and the CLI each did their own way: choosing the engine
(1fichier-dl or aria2c/curl), resolving the direct link in the browser, and requesting a new link
only when the server rejects the current one also for curl (LinkExpiredError).
"""
import asyncio
import logging
from pathlib import Path
from typing import Callable, Optional

import downloader
import fichier_downloader
import resolver
from downloader import mask_url

logger = logging.getLogger(__name__)

# Different links attempted per item; each new link waits a bit more, since redoing the
# Turnstile in rapid sequence can worsen a temporary IP block.
MAX_LINK_ATTEMPTS = 4
RE_RESOLVE_DELAY = 60  # seconds, multiplied by the link number
RESOLVE_RETRY_DELAY = 3
ENGINE_ATTEMPTS = 3
ENGINE_RETRY_DELAY = 3

_PERMANENT_ERRORS = (
    "password", "incorrectpassword",
    "link unavailable", "file not found",
)
_CONNECTION_ERRORS = (
    "server not found", "connection refused",
    "connection timed out", "dns", "name or service not known", "unreachable", "timeout",
)


class ItemDownloadError(RuntimeError):
    """Permanent failure downloading the item (attempts exhausted or unsolvable error)."""


def is_permanent_error(message: str) -> bool:
    """Errors not worth repeating on the same link (wrong password, dead link)."""
    return any(marker in message.lower() for marker in _PERMANENT_ERRORS)


def wants_fichier_engine(url: str) -> bool:
    return "1fichier" in url.lower()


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
    """Downloads using the 1fichier-dl engine, retrying only errors that may be transient."""
    last_error = "unknown error"
    for attempt in range(1, ENGINE_ATTEMPTS + 1):
        if _cancelled(cancel_event):
            raise ItemDownloadError("canceled by the user")
        if attempt > 1:
            logger.info(f"Retry attempt {attempt}/{ENGINE_ATTEMPTS} for {item_name} (1fichier-dl)")
            await asyncio.sleep(ENGINE_RETRY_DELAY)
        try:
            return await fichier_downloader.download_1fichier_file(
                url=url,
                output_dir=output_dir,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                # Each file has its own password, described on the game page (chosen by the LLM).
                password=password or None,
            )
        except asyncio.CancelledError:
            if _cancelled(cancel_event):
                raise ItemDownloadError("canceled by the user")
            raise
        except Exception as error:
            last_error = str(error)
            if is_permanent_error(last_error):
                logger.warning(f"Permanent error for {item_name}; no point retrying: {last_error}")
                break
            if any(marker in last_error.lower() for marker in _CONNECTION_ERRORS):
                logger.warning(f"Server unreachable for {item_name}: {last_error}")
                break
            logger.warning(f"1fichier-dl failure for {item_name} (attempt {attempt}/{ENGINE_ATTEMPTS}): {last_error}")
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
    """Downloads an item and returns the file path; raises ItemDownloadError if it fails.

    ``progress_callback(percent, speed, eta, downloaded, total, tool_name)`` may be
    synchronous or asynchronous. ``notify`` receives short messages for the user (CLI).
    """
    say = notify or (lambda message: None)

    if wants_fichier_engine(raw_url):
        say(f"📥 Downloading {item_name} with the 1fichier-dl engine...")
        return await _download_with_engine(raw_url, output_dir, item_name, password, progress_callback, cancel_event)

    last_error = "unknown error"
    for link_idx in range(MAX_LINK_ATTEMPTS):
        if _cancelled(cancel_event):
            raise ItemDownloadError("canceled by the user")
        say(f"🔗 Resolving link for {item_name}" + (f" (link {link_idx + 1}/{MAX_LINK_ATTEMPTS})..." if link_idx else "..."))
        try:
            resolved = await resolver.resolve_download_url(raw_url)
        except resolver.ResolverHumanCheckError as error:
            # CAPTCHA/Turnstile: retrying doesn't resolve it alone.
            raise ItemDownloadError(f"human verification required: {error}") from error
        except Exception as error:
            last_error = f"resolution failed: {error}"
            logger.error(f"Failed to resolve link for {item_name} (link {link_idx + 1}): {error}")
            await asyncio.sleep(RESOLVE_RETRY_DELAY)
            continue
        direct_url = resolved.url
        logger.info(f"Direct URL resolved (link {link_idx + 1}): {mask_url(direct_url)}")

        # Link resolved to 1fichier (e.g. from downloadgameps3): use the engine.
        if wants_fichier_engine(direct_url):
            say(f"📥 Downloading {item_name} with the 1fichier-dl engine...")
            return await _download_with_engine(direct_url, output_dir, item_name, password, progress_callback, cancel_event)

        say(f"⬇️ Downloading {item_name} with aria2c...")
        try:
            return await downloader.download_file(
                url=direct_url,
                output_dir=output_dir,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                use_curl="1fichier" in direct_url.lower(),  # aria2c gets 410/Gone on 1fichier
                cookies=resolved.cookies,
            )
        except asyncio.CancelledError:
            if _cancelled(cancel_event):
                raise ItemDownloadError("canceled by the user")
            raise
        except downloader.LinkExpiredError as error:
            last_error = str(error)
            logger.warning(f"Link {link_idx + 1} of {item_name} rejected: {error}")
            if link_idx == MAX_LINK_ATTEMPTS - 1:
                break
            if error.http_status in (403, 429) and link_idx >= 1:
                logger.warning(
                    f"New links keep getting rejected (HTTP {error.http_status}): "
                    "possible temporary IP block, not an expired link"
                )
            wait = RE_RESOLVE_DELAY * (link_idx + 1)
            say(f"⏳ Waiting {wait}s before resolving a new link...")
            await asyncio.sleep(wait)
        except Exception as error:
            # The downloader has already exhausted aria2c, final URL, and curl: repeating the same doesn't help.
            raise ItemDownloadError(str(error)) from error

    raise ItemDownloadError(f"{last_error} (after {MAX_LINK_ATTEMPTS} links)")
