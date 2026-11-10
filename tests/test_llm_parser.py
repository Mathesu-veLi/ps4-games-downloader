"""O log da análise deve ter os candidatos formatados, mas não o prompt inteiro."""
import html
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import llm_parser  # noqa: E402
import logger_utils  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "spider_man_candidatos.txt"
RESPONSE = (
    '{"title": "Marvel’s Spider-Man", "cusa": "CUSA02299", "region": "USA",'
    ' "has_portuguese_audio": true, "has_portuguese_subtitles": true,'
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
             "content_html": "".join(f"<p>{html.escape(l)}</p>" for l in body.splitlines())}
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


if __name__ == "__main__":
    unittest.main()
