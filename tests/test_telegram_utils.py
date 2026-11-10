"""Escape de Markdown e edição tolerante a falhas das mensagens de status."""
import asyncio
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from telegram.error import BadRequest, NetworkError  # noqa: E402

import telegram_utils  # noqa: E402

PARSE_ERROR = "Can't parse entities: can't find end of the entity starting at byte offset 1144"


class FakeMessage:
    """Message que falha com os erros dados, na ordem, e depois aceita."""

    def __init__(self, *errors):
        self.errors, self.calls = list(errors), []

    async def edit_text(self, text, **kwargs):
        self.calls.append((text, kwargs))
        if self.errors:
            raise self.errors.pop(0)


class MdEscapeTests(unittest.TestCase):
    def test_escapa_os_underscores_do_nome_do_arquivo_do_log(self):
        name = "[SPSX]-MARVELS_SPIDERMAN_CUSA02299-USA_EXP1_THE_HEIST_DLC_FXD"
        escaped = telegram_utils.md_escape(name)
        self.assertEqual(escaped.count(r"\_"), 7)
        self.assertEqual(escaped.count(r"\["), 1)
        self.assertIsNone(re.search(r"(?<!\\)[_*`\[]", escaped))

    def test_nao_altera_texto_sem_caracteres_especiais(self):
        self.assertEqual(telegram_utils.md_escape("DLC 1.2 - Akirabox"), "DLC 1.2 - Akirabox")


class SafeEditTests(unittest.TestCase):
    def run_edit(self, message, **kwargs):
        return asyncio.run(telegram_utils.safe_edit(message, "texto", **kwargs))

    def test_markdown_rejeitado_reenvia_como_texto_puro(self):
        message = FakeMessage(BadRequest(PARSE_ERROR))
        self.assertTrue(self.run_edit(message, parse_mode="Markdown"))
        self.assertEqual(len(message.calls), 2)
        self.assertEqual(message.calls[0][1]["parse_mode"], "Markdown")
        self.assertIsNone(message.calls[1][1]["parse_mode"])

    def test_mensagem_nao_modificada_nao_e_erro_nem_repete(self):
        message = FakeMessage(BadRequest("Message is not modified: exactly the same"))
        self.assertTrue(self.run_edit(message, parse_mode="Markdown"))
        self.assertEqual(len(message.calls), 1)

    def test_falhas_do_telegram_nunca_sobem(self):
        for error in (BadRequest("Message to edit not found"), NetworkError("timeout")):
            message = FakeMessage(error)
            self.assertFalse(self.run_edit(message, parse_mode="Markdown"))
            self.assertEqual(len(message.calls), 1)

    def test_edicao_normal_devolve_true(self):
        message = FakeMessage()
        self.assertTrue(self.run_edit(message, parse_mode="Markdown"))


if __name__ == "__main__":
    unittest.main()
