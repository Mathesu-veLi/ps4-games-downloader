"""O log da análise deve ter os candidatos formatados, mas não o prompt inteiro."""
import html
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import llm_parser  # noqa: E402
import logger_utils  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "spider_man_candidatos.txt"
RESPONSE = (
    '{"title": "Marvel’s Spider-Man", "cusa": "CUSA02299", "region": "USA",'
    ' "has_preferred_audio": true, "has_preferred_subtitles": true,'
    ' "audio_languages": [], "subtitle_languages": [], "archive_password": "DLPSGAME.COM",'
    ' "game_base_url": null, "update_title": null, "reason_for_update_choice": null,'
    ' "update_url": null, "dlc_urls": []}'
)


class FakeProvider(llm_parser.BaseLLMProvider):
    model = "fake"

    def generate_json(self, prompt: str) -> str:
        self.prompt = prompt
        return RESPONSE


class LlmLogTests(unittest.TestCase):
    def test_log_tem_candidatos_formatados_e_nao_o_prompt(self):
        provider = FakeProvider()
        original_provider, original_dir = llm_parser.get_provider, logger_utils.LOGS_DIR
        llm_parser.get_provider = lambda model=None: provider
        logger_utils.LOGS_DIR = Path(tempfile.mkdtemp())
        self.addCleanup(setattr, llm_parser, "get_provider", original_provider)
        self.addCleanup(setattr, logger_utils, "LOGS_DIR", original_dir)

        raw = FIXTURE.read_text(encoding="utf-8")
        pages = [
            {"title": "Jogo PS4", "url": url,
             "content_html": "".join(f"<p>{html.escape(row)}</p>" for row in body.splitlines())}
            for _, url, body in re.findall(r"##### (\d+) (\S+)\n(.*?)(?=\n##### |\Z)", raw, re.S)
        ]
        with logger_utils.GameLogger("Spider-man") as glog:
            llm_parser.parse_game_candidates(pages, "Spider-man")
        log = glog.filepath.read_text(encoding="utf-8")

        self.assertIn("=== CANDIDATO 2: Marvel’s Spider-Man ===", log)
        self.assertIn("[CUSA11993 · EUR · v1.19]", log)
        self.assertNotIn("PERFIL DO CONSOLE", log)  # instruções fixas do prompt
        self.assertNotIn("RESPONDA OBRIGATORIAMENTE", log)
        self.assertIn(f"Prompt enviado: {len(provider.prompt)} caracteres", log)
        self.assertIn('"cusa": "CUSA02299"', log)  # a resposta bruta continua registrada
        self.assertIn("=== CANDIDATO 2: Marvel’s Spider-Man ===", provider.prompt)


class SelectionRulesTests(unittest.TestCase):
    def test_usa_idioma_e_ordem_de_regioes_informados(self):
        rules = llm_parser.build_selection_rules(
            "Japonês", [config.Region.JPN, config.Region.ASIA, config.Region.USA]
        )
        self.assertIn("ÁUDIO / VOZ em Japonês", rules)
        self.assertIn("JPN > ASIA > USA", rules)
        self.assertNotIn("EUR", rules)
        self.assertNotIn("PT-BR", rules)

    def test_aceita_regioes_como_texto_em_qualquer_caixa(self):
        rules = llm_parser.build_selection_rules("Inglês", ["eur", " usa "])
        self.assertIn("EUR > USA", rules)

    def test_lista_de_regioes_vazia_e_erro(self):
        with self.assertRaises(ValueError):
            llm_parser.build_selection_rules("Inglês", [])

    def test_prompt_enviado_a_llm_reflete_o_config(self):
        provider = FakeProvider()
        with mock.patch.object(llm_parser, "get_provider", lambda model=None: provider), \
                mock.patch.object(config, "PREFERRED_LANGUAGE", "Espanhol"), \
                mock.patch.object(config, "PREFERRED_REGIONS", [config.Region.EUR, config.Region.USA]), \
                mock.patch.object(logger_utils, "LOGS_DIR", Path(tempfile.mkdtemp())):
            page = {"title": "Jogo", "url": "https://x/y", "content_html": "<p>CUSA00001 EUR</p>"}
            with logger_utils.GameLogger("Jogo"):
                llm_parser.parse_game_candidates([page], "Jogo")
        self.assertIn("ÁUDIO / VOZ em Espanhol", provider.prompt)
        self.assertIn("EUR > USA", provider.prompt)
        self.assertNotIn("Português (PT-BR)", provider.prompt)


if __name__ == "__main__":
    unittest.main()
