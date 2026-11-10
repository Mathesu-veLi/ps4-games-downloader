"""Utilidades para mensagens do Telegram: escape de Markdown e edição tolerante a falhas."""
import logging
import re

from telegram.error import BadRequest, TelegramError

logger = logging.getLogger(__name__)

_MARKDOWN_SPECIAL = re.compile(r"([_*`\[])")


def md_escape(text: object) -> str:
    """Escapa o que o Markdown do Telegram trata como formatação (_ * ` [).

    Nomes de arquivo como 'EXP1_THE_HEIST_DLC.pkg' abrem entidades de itálico sem
    fechamento e fazem o Telegram rejeitar a mensagem inteira.
    """
    return _MARKDOWN_SPECIAL.sub(r"\\\1", str(text))


async def safe_edit(message, text: str, **kwargs) -> bool:
    """Edita a mensagem de status sem nunca levantar erro do Telegram.

    Atualizar o status é cosmético: se falhar, o download não pode ser abortado. Se o
    Markdown for rejeitado, reenvia o mesmo texto sem formatação. Devolve True se a
    mensagem ficou atualizada.
    """
    try:
        await message.edit_text(text, **kwargs)
        return True
    except BadRequest as error:
        reason = str(error).lower()
        if "not modified" in reason:
            return True
        if "parse entities" in reason and kwargs.get("parse_mode"):
            logger.warning(f"Markdown rejeitado pelo Telegram ({error}); reenviando como texto puro")
            return await safe_edit(message, text, **{**kwargs, "parse_mode": None})
        logger.warning(f"Falha ao editar a mensagem de status: {error}")
    except TelegramError as error:
        logger.warning(f"Falha ao editar a mensagem de status: {error}")
    return False
