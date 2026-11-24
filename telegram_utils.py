"""Utilities for Telegram messages: Markdown escaping and fault-tolerant editing."""
import logging
import re

from telegram.error import BadRequest, TelegramError

logger = logging.getLogger(__name__)

_MARKDOWN_SPECIAL = re.compile(r"([_*`\[])")


def md_escape(text: object) -> str:
    """Escapes what Telegram Markdown treats as formatting (_ * ` [).

    File names like 'EXP1_THE_HEIST_DLC.pkg' open italic entities without
    closing and cause Telegram to reject the entire message.
    """
    return _MARKDOWN_SPECIAL.sub(r"\\\1", str(text))


async def safe_edit(message, text: str, **kwargs) -> bool:
    """Edits the status message without ever raising a Telegram error.

    Updating status is cosmetic: if it fails, the download cannot be aborted. If
    Markdown is rejected, resends the same text without formatting. Returns True if the
    message was updated.
    """
    try:
        await message.edit_text(text, **kwargs)
        return True
    except BadRequest as error:
        reason = str(error).lower()
        if "not modified" in reason:
            return True
        if "parse entities" in reason and kwargs.get("parse_mode"):
            logger.warning(f"Markdown rejected by Telegram ({error}); resending as plain text")
            return await safe_edit(message, text, **{**kwargs, "parse_mode": None})
        logger.warning(f"Failed to edit status message: {error}")
    except TelegramError as error:
        logger.warning(f"Failed to edit status message: {error}")
    return False
