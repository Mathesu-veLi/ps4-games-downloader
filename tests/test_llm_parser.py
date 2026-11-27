"""The analysis log should have the formatted candidates, but not the full prompt."""
import html
import json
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
            {"title": "Game PS4", "url": url,
             "content_html": "".join(f"<p>{html.escape(row)}</p>" for row in body.splitlines())}
            for _, url, body in re.findall(r"##### (\d+) (\S+)\n(.*?)(?=\n##### |\Z)", raw, re.S)
        ]
        with logger_utils.GameLogger("Spider-man") as glog:
            llm_parser.parse_game_candidates(pages, "Spider-man")
        log = glog.filepath.read_text(encoding="utf-8")

        self.assertIn("=== CANDIDATE 2: Marvel’s Spider-Man ===", log)
        self.assertIn("[CUSA11993 · EUR · v1.19]", log)
        self.assertNotIn("CONSOLE PROFILE", log)  # fixed prompt instructions
        self.assertNotIn("RESPOND MANDATORILY", log)
        self.assertIn(f"Prompt sent: {len(provider.prompt)} characters", log)
        self.assertIn('"cusa": "CUSA02299"', log)  # the raw response is still recorded
        self.assertIn("=== CANDIDATE 2: Marvel’s Spider-Man ===", provider.prompt)


def fixture_pages():
    raw = FIXTURE.read_text(encoding="utf-8")
    return [
        {"title": "Game PS4", "url": url,
         "content_html": "".join(f"<p>{html.escape(row)}</p>" for row in body.splitlines())}
        for _, url, body in re.findall(r"##### (\d+) (\S+)\n(.*?)(?=\n##### |\Z)", raw, re.S)
    ]


class MirrorsTests(unittest.TestCase):
    UPDATE = "https://akirabox.com/5pVzN8NVm7wv/file"
    UPDATE_MIRROR = "https://1fichier.com/?4darzu649icz1ooxht9r"

    def parse(self, **fields):
        class Provider(FakeProvider):
            def generate_json(self, prompt):
                data = json.loads(RESPONSE)
                data.update(fields)
                return json.dumps(data)

        original = llm_parser.get_provider
        llm_parser.get_provider = lambda model=None: Provider()
        self.addCleanup(setattr, llm_parser, "get_provider", original)
        return llm_parser.parse_game_candidates(fixture_pages(), "Spider-man")

    def test_guarda_os_mirrors_do_link_escolhido(self):
        release = self.parse(update_url=self.UPDATE)
        self.assertEqual(release.mirrors, {self.UPDATE: [self.UPDATE_MIRROR]})
        self.assertEqual(release.mirrors_for(self.UPDATE), [self.UPDATE_MIRROR])

    def test_link_sem_alternativas_ou_desconhecido_nao_tem_mirrors(self):
        release = self.parse(update_url="https://akirabox.com/naoexiste/file")
        self.assertEqual(release.mirrors, {})
        self.assertEqual(release.mirrors_for("https://akirabox.com/naoexiste/file"), [])

    def test_resposta_sem_links_nao_tem_mirrors(self):
        self.assertEqual(self.parse().mirrors, {})


class SelectionRulesTests(unittest.TestCase):
    def test_usa_idioma_e_ordem_de_regioes_informados(self):
        rules = llm_parser.build_selection_rules(
            "Japanese", [config.Region.JPN, config.Region.ASIA, config.Region.USA]
        )
        self.assertIn("AUDIO / VOICE in Japanese", rules)
        self.assertIn("JPN > ASIA > USA", rules)
        self.assertNotIn("EUR", rules)
        self.assertNotIn("PT-BR", rules)

    def test_aceita_regioes_como_texto_em_qualquer_caixa(self):
        rules = llm_parser.build_selection_rules("English", ["eur", " usa "])
        self.assertIn("EUR > USA", rules)

    def test_lista_de_regioes_vazia_e_erro(self):
        with self.assertRaises(ValueError):
            llm_parser.build_selection_rules("English", [])

    def test_prompt_enviado_a_llm_reflete_o_config(self):
        provider = FakeProvider()
        with mock.patch.object(llm_parser, "get_provider", lambda model=None: provider), \
                mock.patch.object(config, "PREFERRED_LANGUAGE", "Spanish"), \
                mock.patch.object(config, "PREFERRED_REGIONS", [config.Region.EUR, config.Region.USA]), \
                mock.patch.object(logger_utils, "LOGS_DIR", Path(tempfile.mkdtemp())):
            page = {"title": "Game", "url": "https://x/y", "content_html": "<p>CUSA00001 EUR</p>"}
            with logger_utils.GameLogger("Game"):
                llm_parser.parse_game_candidates([page], "Game")
        self.assertIn("AUDIO / VOICE in Spanish", provider.prompt)
        self.assertIn("EUR > USA", provider.prompt)
        self.assertNotIn("Portuguese (PT-BR)", provider.prompt)


if __name__ == "__main__":
    unittest.main()
