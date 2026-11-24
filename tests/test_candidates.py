"""Formatting tests for candidate posts, with real excerpts from the site (fixture)."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import candidates  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "spider_man_candidatos.txt"


def load() -> dict[int, tuple[str, str]]:
    raw = FIXTURE.read_text(encoding="utf-8")
    found = re.finditer(r"##### (\d+) (\S+)\n(.*?)(?=\n##### |\Z)", raw, re.S)
    return {int(m[1]): (m[2], m[3]) for m in found}


def fmt(n: int) -> str:
    url, body = load()[n]
    return candidates.format_candidate(n, "Jogo PS4", url, body)


class FormatCandidateTests(unittest.TestCase):
    def test_usa_o_nome_do_jogo_da_ficha_em_vez_do_titulo_generico(self):
        text = fmt(1)
        self.assertIn("=== CANDIDATE 1: Marvel’s Spider-Man Miles Morales ===", text)
        self.assertNotIn("Jogo PS4", text)
        self.assertIn("Info: languages Multi | year 2020 | genre Action", text)

    def test_agrupa_por_versao_e_funde_cabecalhos_repetidos(self):
        text = fmt(2)
        self.assertEqual(text.count("[CUSA11993 · EUR · v1.19]"), 1)
        self.assertIn("[CUSA11994 · EUR · v1.19]", text)
        self.assertIn("[CUSA02299 · USA · v1.19 · @Fugazi]", text)
        self.assertIn("[CUSA02299 · USA · v1.18]", text)

    def test_akirabox_vem_primeiro_e_sem_parametro_de_afiliado(self):
        text = fmt(1)
        line = next(row for row in text.splitlines() if row.strip().startswith("Update 1.14 (7.50+)"))
        self.assertLess(line.index("[Akirabox]"), line.index("[1fichier]"))
        self.assertNotIn("af=", text)

    def test_remove_mirrors_sem_link_e_a_sinopse(self):
        text = fmt(2)
        for noise in ("Lets", "Mediafire", "1Cloude", "When a new villain", "Thank @"):
            self.assertNotIn(noise, text)

    def test_mantem_rotulos_das_senhas_e_marca_pastas(self):
        text = fmt(2)
        self.assertIn("Password unlock: downloadgameps3.com", text)
        self.assertIn("Password unrar: Karoosh", text)
        self.assertIn("[1fichier (folder)] https://1fichier.com/dir/", text)
        self.assertIn("[Akirabox (folder)] https://akirabox.com/l76mZjQomanY/folder", text)

    def test_reduz_o_tamanho_sem_perder_nenhum_link_direto(self):
        for n, (url, body) in load().items():
            text = candidates.format_candidate(n, "x", url, body)
            self.assertLess(len(text), len(body))
            for link in re.findall(r"<(https?://(?:akirabox|1fichier)[^>]+)>", body):
                self.assertIn(re.sub(r"[&?]af=\d+", "", link), text)

    def test_sem_estrutura_reconhecivel_devolve_o_texto_original(self):
        text = candidates.format_candidate(1, "Game X", "https://x.test/", "Just a loose paragraph.")
        self.assertIn("=== CANDIDATE 1: Game X ===", text)
        self.assertIn("Just a loose paragraph.", text)


if __name__ == "__main__":
    unittest.main()
