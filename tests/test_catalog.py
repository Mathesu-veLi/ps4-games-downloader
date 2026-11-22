import asyncio
import base64
import sys
import unittest
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import catalog  # noqa: E402


def search_page(*items):
    """HTML mínimo de uma página de busca com os títulos/URLs informados."""
    posts = "".join(
        f'<h2 class="post-title"><a href="{url}">{title}</a></h2>' for title, url in items
    )
    return f"<html><body>{posts}</body></html>"


def run(coro):
    return asyncio.run(coro)


class QueryVariationsTest(unittest.TestCase):
    def test_consulta_original_vem_primeiro(self):
        self.assertEqual(catalog._query_variations("Spider Man")[0], "Spider Man")

    def test_gera_variacoes_com_hifen_e_sem_espaco(self):
        variations = catalog._query_variations("Spider-Man")
        for expected in ("SpiderMan", "Spider Man", "spiderman"):
            self.assertIn(expected, variations)

    def test_remove_artigo_inicial(self):
        self.assertIn("Last of Us", catalog._query_variations("The Last of Us"))

    def test_sem_duplicatas(self):
        variations = catalog._query_variations("Bloodborne")
        self.assertEqual(len(variations), len(set(variations)))


class RelevanceScoreTest(unittest.TestCase):
    def test_titulo_que_comeca_com_a_busca_vence(self):
        a = catalog._relevance_score("Bloodborne PS4", "bloodborne")
        b = catalog._relevance_score("Dark Bloodborne", "bloodborne")
        self.assertLess(a, b)

    def test_titulo_mais_curto_vence_variante_longa(self):
        a = catalog._relevance_score("Spider Man PS4", "spider man")
        b = catalog._relevance_score("Spider Man Miles Morales PS4", "spider man")
        self.assertLess(a, b)


class SecureDataTest(unittest.TestCase):
    def test_decodifica_payload_base64(self):
        payload = base64.b64encode('<a href="https://x.test/f">Baixar</a>'.encode("utf-8")).decode()
        soup = BeautifulSoup(f'<div class="secure-data" data-payload="{payload}"></div>', "html.parser")
        catalog._decode_secure_data_elements(soup)
        self.assertEqual(soup.find("a")["href"], "https://x.test/f")

    def test_payload_invalido_nao_quebra(self):
        soup = BeautifulSoup('<div class="secure-data" data-payload="@@@"></div>', "html.parser")
        catalog._decode_secure_data_elements(soup)  # não deve lançar
        self.assertIsNone(soup.find("a"))


class SearchGamesTest(unittest.TestCase):
    def search(self, pages, query="Bloodborne", limit=5):
        fetch = mock.AsyncMock(side_effect=pages if isinstance(pages, list) else None, return_value=None if isinstance(pages, list) else pages)
        with mock.patch.object(catalog, "_fetch_html", fetch):
            return run(catalog.search_games(query, limit=limit)), fetch

    def test_prioriza_ps4_e_descarta_outras_plataformas(self):
        page = search_page(
            ("Bloodborne PS3", "https://dlpsgame.com/bloodborne-ps3/"),
            ("Bloodborne PS4", "https://dlpsgame.com/bloodborne-ps4/"),
            ("Bloodborne Poster", "https://dlpsgame.com/bloodborne-poster/"),
        )
        results, _ = self.search(page)
        self.assertEqual([r["title"] for r in results], ["Bloodborne PS4", "Bloodborne Poster"])

    def test_filtra_titulos_sem_relacao_com_a_busca(self):
        page = search_page(
            ("Bloodborne PS4", "https://dlpsgame.com/bloodborne-ps4/"),
            ("FIFA 23 PS4", "https://dlpsgame.com/fifa-23-ps4/"),
        )
        results, _ = self.search(page)
        self.assertEqual([r["title"] for r in results], ["Bloodborne PS4"])

    def test_respeita_o_limite(self):
        page = search_page(*[(f"Bloodborne {i} PS4", f"https://dlpsgame.com/b{i}-ps4/") for i in range(6)])
        results, _ = self.search(page, limit=3)
        self.assertEqual(len(results), 3)

    def test_tenta_a_proxima_variacao_quando_a_primeira_nao_acha(self):
        vazio = search_page()
        achou = search_page(("SpiderMan PS4", "https://dlpsgame.com/spiderman-ps4/"))
        results, fetch = self.search([vazio, achou], query="Spider Man")
        self.assertEqual(results[0]["url"], "https://dlpsgame.com/spiderman-ps4/")
        self.assertEqual(fetch.await_count, 2)

    def test_sem_resultados_devolve_lista_vazia(self):
        results, _ = self.search(search_page())
        self.assertEqual(results, [])

    def test_remove_urls_duplicadas(self):
        page = search_page(
            ("Bloodborne PS4", "https://dlpsgame.com/bloodborne-ps4/"),
            ("Bloodborne PS4 ", "https://dlpsgame.com/bloodborne-ps4/"),
        )
        results, _ = self.search(page)
        self.assertEqual(len(results), 1)


class GamePageContentTest(unittest.TestCase):
    def test_extrai_titulo_e_corpo_da_postagem(self):
        html = (
            "<html><head><title>site</title></head><body>"
            '<h1 class="post-title">Bloodborne PS4</h1>'
            '<div class="post-body">CUSA00900 links</div><div>rodape</div></body></html>'
        )
        with mock.patch.object(catalog, "_fetch_html", mock.AsyncMock(return_value=html)):
            page = run(catalog.get_game_page_content("https://dlpsgame.com/bloodborne-ps4/"))
        self.assertEqual(page["title"], "Bloodborne PS4")
        self.assertIn("CUSA00900", page["content_html"])
        self.assertNotIn("rodape", page["content_html"])
        self.assertEqual(page["url"], "https://dlpsgame.com/bloodborne-ps4/")

    def test_sem_corpo_usa_a_pagina_inteira(self):
        html = "<html><head><title>Jogo X</title></head><body><p>conteudo</p></body></html>"
        with mock.patch.object(catalog, "_fetch_html", mock.AsyncMock(return_value=html)):
            page = run(catalog.get_game_page_content("https://x.test/"))
        self.assertEqual(page["title"], "Jogo X")
        self.assertIn("conteudo", page["content_html"])


class FetchHtmlTest(unittest.TestCase):
    def test_kitsune_e_a_primeira_opcao(self):
        kitsune = mock.AsyncMock(return_value="via-kitsune")
        direct = mock.AsyncMock(return_value="direto")
        with mock.patch.object(catalog, "_KITSUNE_AVAILABLE", True), \
                mock.patch.object(catalog.config, "USE_KITSUNE", True), \
                mock.patch.object(catalog, "_fetch_html_via_kitsune", kitsune), \
                mock.patch.object(catalog, "_fetch_html_direct", direct):
            self.assertEqual(run(catalog._fetch_html("https://x.test")), "via-kitsune")
        direct.assert_not_called()

    def test_cai_no_http_direto_quando_o_kitsune_falha(self):
        kitsune = mock.AsyncMock(side_effect=ConnectionError("navegador fechado"))
        direct = mock.AsyncMock(return_value="direto")
        with mock.patch.object(catalog, "_KITSUNE_AVAILABLE", True), \
                mock.patch.object(catalog.config, "USE_KITSUNE", True), \
                mock.patch.object(catalog, "_fetch_html_via_kitsune", kitsune), \
                mock.patch.object(catalog, "_fetch_html_direct", direct):
            self.assertEqual(run(catalog._fetch_html("https://x.test")), "direto")

    def test_use_kitsune_falso_vai_direto_ao_http(self):
        kitsune = mock.AsyncMock()
        direct = mock.AsyncMock(return_value="direto")
        with mock.patch.object(catalog, "_KITSUNE_AVAILABLE", True), \
                mock.patch.object(catalog.config, "USE_KITSUNE", False), \
                mock.patch.object(catalog, "_fetch_html_via_kitsune", kitsune), \
                mock.patch.object(catalog, "_fetch_html_direct", direct):
            self.assertEqual(run(catalog._fetch_html("https://x.test")), "direto")
        kitsune.assert_not_called()


if __name__ == "__main__":
    unittest.main()
