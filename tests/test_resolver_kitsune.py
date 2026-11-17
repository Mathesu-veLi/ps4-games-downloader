import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import resolver  # noqa: E402

FOLDER_URL = "https://akirabox.to/AbC123/folder"
FILE_LINK = "https://akirabox.to/Zz9/file"


def fake_tools(**overrides):
    """Dublê do módulo `kitsune.tools` com respostas mínimas válidas."""
    base = dict(
        browser_tabs=mock.Mock(return_value={"ok": True, "tabId": 7}),
        browser_links=mock.Mock(return_value={"ok": True, "links": []}),
        browser_page_text=mock.Mock(return_value={"text": ""}),
        browser_page_info=mock.Mock(return_value={}),
        browser_snapshot=mock.Mock(return_value={"snapshot": ""}),
        browser_cookies=mock.Mock(return_value={"ok": True, "cookies": []}),
        browser_click=mock.Mock(return_value={"ok": False}),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def with_tools(tools):
    return mock.patch.object(resolver, "tools", tools, create=True)


class PageReadersTest(unittest.TestCase):
    def test_page_links_filtra_itens_que_nao_sao_dict(self):
        tools = fake_tools(
            browser_links=mock.Mock(return_value={"ok": True, "links": [{"href": "a"}, "lixo", None]})
        )
        with with_tools(tools):
            self.assertEqual(resolver._page_links(1), [{"href": "a"}])

    def test_page_links_devolve_lista_vazia_em_erro(self):
        tools = fake_tools(browser_links=mock.Mock(side_effect=RuntimeError("sem navegador")))
        with with_tools(tools):
            self.assertEqual(resolver._page_links(1), [])

    def test_page_text_devolve_vazio_em_erro(self):
        tools = fake_tools(browser_page_text=mock.Mock(side_effect=RuntimeError("x")))
        with with_tools(tools):
            self.assertEqual(resolver._page_text(1), "")

    def test_needs_human_check_so_para_human_check_ou_sign_in(self):
        info = {"needs_user": {"reason": "human_check"}}
        with with_tools(fake_tools(browser_page_info=mock.Mock(return_value=info))):
            self.assertEqual(resolver._needs_human_check(1), info["needs_user"])
        outro = {"needs_user": {"reason": "outra_coisa"}}
        with with_tools(fake_tools(browser_page_info=mock.Mock(return_value=outro))):
            self.assertIsNone(resolver._needs_human_check(1))


class TurnstileHelpersTest(unittest.TestCase):
    def test_sitekey_vem_do_iframe(self):
        tree = '<iframe src="https://challenges.cloudflare.com/x?sitekey=0xAbC123&a=1">'
        with with_tools(fake_tools(browser_snapshot=mock.Mock(return_value={"snapshot": tree}))):
            self.assertEqual(resolver._extract_turnstile_sitekey(1), "0xAbC123")

    def test_sitekey_vem_do_data_sitekey(self):
        tree = '<div class="cf-turnstile" data-sitekey="0xDEF456"></div>'
        with with_tools(fake_tools(browser_snapshot=mock.Mock(return_value={"snapshot": tree}))):
            self.assertEqual(resolver._extract_turnstile_sitekey(1), "0xDEF456")

    def test_click_tenta_proximo_seletor_ate_acertar(self):
        click = mock.Mock(side_effect=[{"ok": False}, RuntimeError("x"), {"ok": True}])
        with with_tools(fake_tools(browser_click=click)):
            self.assertTrue(resolver._click_turnstile_widget(1))
        self.assertEqual(click.call_count, 3)

    def test_click_devolve_false_quando_nenhum_seletor_funciona(self):
        with with_tools(fake_tools()):
            self.assertFalse(resolver._click_turnstile_widget(1))

    def test_wait_devolve_link_de_download_assim_que_aparece(self):
        link = "https://akirabox.to/download/xyz?t=1"
        tools = fake_tools(browser_links=mock.Mock(return_value={"ok": True, "links": [{"href": link}]}))

        async def run():
            with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
                return await resolver._wait_for_turnstile_token(1, max_wait_seconds=5)

        with with_tools(tools):
            self.assertEqual(asyncio.run(run()), link)


class CookiesTest(unittest.TestCase):
    def test_mantem_apenas_cookies_do_akirabox_cloudflare_ou_sem_dominio(self):
        cookies = [
            {"domain": ".akirabox.to", "name": "sess", "value": "1"},
            {"domain": ".cloudflare.com", "name": "cf", "value": "2"},
            {"domain": "", "name": "local", "value": "3"},
            {"domain": ".outro.com", "name": "x", "value": "4"},
            {"domain": ".akirabox.to", "name": "vazio", "value": ""},
        ]
        tools = fake_tools(browser_cookies=mock.Mock(return_value={"ok": True, "cookies": cookies}))
        with with_tools(tools):
            self.assertEqual(
                resolver._extract_akirabox_cookies(1),
                {"sess": "1", "cf": "2", "local": "3"},
            )

    def test_devolve_vazio_em_erro(self):
        tools = fake_tools(browser_cookies=mock.Mock(side_effect=RuntimeError("x")))
        with with_tools(tools):
            self.assertEqual(resolver._extract_akirabox_cookies(1), {})


class KitsuneFirstWithFallbackTest(unittest.TestCase):
    """Kitsune é a primeira opção; o método sem navegador só entra se ele falhar."""

    def setUp(self):
        patches = [
            mock.patch.object(resolver, "_KITSUNE_AVAILABLE", True),
            mock.patch.object(resolver.config, "USE_KITSUNE", True),
            mock.patch("asyncio.sleep", new=mock.AsyncMock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_pasta_usa_kitsune_sem_chamar_o_fallback(self):
        tools = fake_tools(
            browser_links=mock.Mock(return_value={"ok": True, "links": [{"href": FILE_LINK}]})
        )
        direct = mock.AsyncMock(return_value=["nao-deveria-ser-usado"])
        with with_tools(tools), \
                mock.patch.object(resolver, "_ensure_kitsune"), \
                mock.patch.object(resolver, "_resolve_akirabox_folder_direct", direct):
            result = asyncio.run(resolver.resolve_akirabox_folder(FOLDER_URL))
        self.assertEqual(result, [FILE_LINK])
        direct.assert_not_called()
        tools.browser_tabs.assert_called()  # abriu e fechou a aba

    def test_pasta_cai_no_metodo_direto_quando_o_navegador_nao_esta_aberto(self):
        tools = fake_tools(browser_tabs=mock.Mock(side_effect=ConnectionError("navegador fechado")))
        direct = mock.AsyncMock(return_value=[FILE_LINK])
        with with_tools(tools), \
                mock.patch.object(resolver, "_ensure_kitsune"), \
                mock.patch.object(resolver, "_resolve_akirabox_folder_direct", direct):
            result = asyncio.run(resolver.resolve_akirabox_folder(FOLDER_URL))
        self.assertEqual(result, [FILE_LINK])
        direct.assert_awaited_once()

    def test_pasta_vai_direto_ao_metodo_sem_navegador_com_use_kitsune_falso(self):
        direct = mock.AsyncMock(return_value=[FILE_LINK])
        kitsune = mock.AsyncMock()
        with mock.patch.object(resolver.config, "USE_KITSUNE", False), \
                mock.patch.object(resolver, "_resolve_akirabox_folder_kitsune", kitsune), \
                mock.patch.object(resolver, "_resolve_akirabox_folder_direct", direct):
            result = asyncio.run(resolver.resolve_akirabox_folder(FOLDER_URL))
        self.assertEqual(result, [FILE_LINK])
        kitsune.assert_not_called()


if __name__ == "__main__":
    unittest.main()
