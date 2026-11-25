import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import resolver  # noqa: E402
import turnstile_solver  # noqa: E402
from turnstile_solver import BrowserResolution, TurnstileSolverError  # noqa: E402

PAGE_URL = "https://akirabox.to/AbC123/file"
LINK = "https://akirabox.to/download/xyz789?token=t"
VIKING_PAGE = "https://vikingfile.com/f/fTILdldW80"
VIKING_DIRECT = "https://vikingfile.com/d/TkCsBcsowT/B_16275_v1.00.rar"


class FindDirectLinkTest(unittest.TestCase):
    def test_acha_o_link_na_ancora(self):
        html = f'<a href="/other">x</a><a href="{LINK}">Download</a>'
        self.assertEqual(resolver._find_direct_download_url(html, PAGE_URL), LINK)

    def test_acha_o_link_no_texto_e_desfaz_o_escape_html(self):
        html = '<script>var u="https://akirabox.com/download/xyz?a=1&amp;b=2";</script>'
        self.assertEqual(
            resolver._find_direct_download_url(html, PAGE_URL),
            "https://akirabox.com/download/xyz?a=1&b=2",
        )

    def test_devolve_none_sem_link(self):
        self.assertIsNone(resolver._find_direct_download_url("<p>Tick the box above first</p>", PAGE_URL))

    def test_ignora_links_de_outro_site(self):
        html = '<a href="https://outro.com/download/abc">x</a>'
        self.assertIsNone(resolver._find_direct_download_url(html, PAGE_URL))


class AkiraboxUrlTest(unittest.TestCase):
    def test_normaliza_dominio_e_sufixo_file(self):
        self.assertEqual(
            resolver._normalize_akirabox_share_url("https://akirabox.com/AbC123"),
            "https://akirabox.to/AbC123/file",
        )

    def test_filtra_so_links_de_arquivo(self):
        links = [
            {"href": "https://akirabox.to/aaa/file", "text": "a"},
            {"href": "https://akirabox.to/aaa/file", "text": "repetido"},
            {"href": "https://akirabox.to/bbb/folder", "text": "pasta"},
            {"href": "https://akirabox.com/ccc/file?x=1", "text": "c"},
        ]
        self.assertEqual(
            resolver._akirabox_file_links(links),
            ["https://akirabox.to/aaa/file", "https://akirabox.com/ccc/file?x=1"],
        )


class ResolveAkiraboxLinkTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.solver = mock.Mock()
        self.solver.resolve_link = mock.AsyncMock()
        patch = mock.patch.object(resolver, "turnstile_solver", self.solver)
        patch.start()
        self.addCleanup(patch.stop)
        sleep = mock.patch.object(resolver.asyncio, "sleep", mock.AsyncMock())
        sleep.start()
        self.addCleanup(sleep.stop)

    async def test_usa_o_link_do_html_sem_abrir_o_navegador(self):
        get_page = mock.AsyncMock(return_value=(f'<a href="{LINK}">Download</a>', {"sid": "1"}))
        with mock.patch.object(resolver, "_get_page", get_page):
            result = await resolver.resolve_akirabox_link(PAGE_URL)
        self.assertEqual(result.url, LINK)
        self.assertEqual(result.cookies, {"sid": "1"})
        self.solver.resolve_link.assert_not_called()

    async def test_abre_o_navegador_quando_o_html_nao_traz_o_link(self):
        get_page = mock.AsyncMock(return_value=("<div id='app'></div>", {"http": "1"}))
        self.solver.resolve_link.return_value = BrowserResolution(url=LINK, cookies={"sid": "browser"})
        with mock.patch.object(resolver, "_get_page", get_page):
            result = await resolver.resolve_akirabox_link(PAGE_URL)
        self.assertEqual(result.url, LINK)
        self.assertEqual(result.cookies, {"sid": "browser"})
        self.solver.resolve_link.assert_awaited_once_with(PAGE_URL)
        self.assertEqual(get_page.await_count, 1)  # repeating the HTTP won't help

    async def test_falha_do_navegador_vira_erro_de_verificacao_sem_repetir(self):
        get_page = mock.AsyncMock(return_value=("<div id='app'></div>", {}))
        self.solver.resolve_link.side_effect = TurnstileSolverError("link did not appear")
        with mock.patch.object(resolver, "_get_page", get_page):
            with self.assertRaises(resolver.ResolverHumanCheckError) as ctx:
                await resolver.resolve_akirabox_link(PAGE_URL)
        self.assertIn("link did not appear", str(ctx.exception))
        self.assertEqual(self.solver.resolve_link.await_count, 1)

    async def test_repete_o_http_em_falha_de_rede(self):
        get_page = mock.AsyncMock(side_effect=[RuntimeError("timeout"), (f'<a href="{LINK}">d</a>', {})])
        with mock.patch.object(resolver, "_get_page", get_page):
            result = await resolver.resolve_akirabox_link(PAGE_URL)
        self.assertEqual(result.url, LINK)
        self.assertEqual(get_page.await_count, 2)

    async def test_pasta_nao_e_resolvida_como_arquivo(self):
        with self.assertRaises(RuntimeError):
            await resolver.resolve_akirabox_link("https://akirabox.to/AbC123/folder")


class ResolveAkiraboxFolderTest(unittest.IsolatedAsyncioTestCase):
    async def test_expande_a_pasta_nos_links_de_arquivo(self):
        html = (
            '<a href="https://akirabox.to/aaa/file">a</a>'
            '<a href="https://akirabox.to/bbb/file">b</a>'
        )
        with mock.patch.object(resolver, "_get_page", mock.AsyncMock(return_value=(html, {}))):
            links = await resolver.resolve_akirabox_folder("https://akirabox.to/AbC123/folder")
        self.assertEqual(links, ["https://akirabox.to/aaa/file", "https://akirabox.to/bbb/file"])


class ResolveVikingfileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.solver = mock.Mock()
        self.solver.resolve_link = mock.AsyncMock()
        patch = mock.patch.object(resolver, "turnstile_solver", self.solver)
        patch.start()
        self.addCleanup(patch.stop)
        sleep = mock.patch.object(resolver.asyncio, "sleep", mock.AsyncMock())
        sleep.start()
        self.addCleanup(sleep.stop)

    async def test_pagina_passa_pelo_navegador_com_o_padrao_do_vikingfile(self):
        self.solver.resolve_link.return_value = BrowserResolution(url=VIKING_DIRECT, cookies={"sid": "v"})
        result = await resolver.resolve_download_url(VIKING_PAGE)
        self.assertEqual(result.url, VIKING_DIRECT)
        self.assertEqual(result.cookies, {"sid": "v"})
        self.solver.resolve_link.assert_awaited_once_with(
            VIKING_PAGE, link_pattern=turnstile_solver._VIKINGFILE_LINK_PATTERN
        )

    async def test_link_direto_nao_e_resolvido_de_novo(self):
        result = await resolver.resolve_download_url(VIKING_DIRECT)
        self.assertEqual(result.url, VIKING_DIRECT)
        self.solver.resolve_link.assert_not_called()

    async def test_dominio_alternativo_tambem_e_resolvido(self):
        self.solver.resolve_link.return_value = BrowserResolution(url=VIKING_DIRECT)
        await resolver.resolve_download_url("https://vik1ngf1le.online/f/abc123XYZ")
        self.solver.resolve_link.assert_awaited_once()

    async def test_falha_do_turnstile_vira_erro_de_verificacao_sem_repetir(self):
        self.solver.resolve_link.side_effect = TurnstileSolverError("link did not appear")
        with self.assertRaises(resolver.ResolverHumanCheckError):
            await resolver.resolve_download_url(VIKING_PAGE)
        self.assertEqual(self.solver.resolve_link.await_count, 1)

    async def test_repete_em_erro_inesperado_do_navegador(self):
        self.solver.resolve_link.side_effect = [RuntimeError("travou"), BrowserResolution(url=VIKING_DIRECT)]
        result = await resolver.resolve_download_url(VIKING_PAGE)
        self.assertEqual(result.url, VIKING_DIRECT)
        self.assertEqual(self.solver.resolve_link.await_count, 2)

    async def test_desiste_depois_das_tentativas(self):
        self.solver.resolve_link.side_effect = RuntimeError("travou")
        with self.assertRaises(RuntimeError):
            await resolver.resolve_download_url(VIKING_PAGE)
        self.assertEqual(self.solver.resolve_link.await_count, 4)


class VikingfileUrlTest(unittest.TestCase):
    def test_reconhece_link_direto_do_arquivo(self):
        self.assertTrue(resolver._is_vikingfile_direct_file_url(VIKING_DIRECT))

    def test_pagina_intermediaria_nao_e_link_direto(self):
        self.assertFalse(resolver._is_vikingfile_direct_file_url(VIKING_PAGE))


class ExtractFileHostLinksTest(unittest.TestCase):
    def test_reconhece_a_pagina_de_arquivo_do_akirabox(self):
        links = [{"href": "https://akirabox.com/AbC123/file"}, {"href": "https://akirabox.com/AbC123/folder"}]
        self.assertEqual(resolver._extract_file_host_links(links, ""), ["https://akirabox.com/AbC123/file"])

    def test_ordena_os_hosts_por_preferencia_mantendo_a_ordem_da_pagina(self):
        links = [
            "https://www.mediafire.com/file/a/x.rar",
            "https://1fichier.com/?abc123",
            "https://vikingfile.com/f/fTILdldW80",
            "https://akirabox.com/AbC123/file",
            "https://ranoz.gg/file/zzz",
        ]
        self.assertEqual(
            resolver._order_by_host_preference(links),
            [links[3], links[2], links[1], links[0], links[4]],
        )


class ResolveDownloadGamePS3LinksTest(unittest.IsolatedAsyncioTestCase):
    LINKS = [
        "https://www.mediafire.com/file/a/x.rar",
        "https://vikingfile.com/f/fTILdldW80",
        "https://akirabox.com/AbC123/file",
    ]

    def setUp(self):
        self.direct = mock.AsyncMock(return_value=list(self.LINKS))
        self.kitsune = mock.AsyncMock()
        for target, value in (
            ("_resolve_downloadgameps3_links_direct", self.direct),
            ("_resolve_downloadgameps3_links_kitsune", self.kitsune),
        ):
            patch = mock.patch.object(resolver, target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def use_kitsune(self, enabled):
        for obj, name in ((resolver.config, "USE_KITSUNE"), (resolver, "_KITSUNE_AVAILABLE")):
            patch = mock.patch.object(obj, name, enabled)
            patch.start()
            self.addCleanup(patch.stop)

    async def test_devolve_todos_os_hosts_com_o_preferido_primeiro(self):
        self.use_kitsune(False)
        links = await resolver.resolve_downloadgameps3_links("https://downloadgameps3.net/archives/1")
        self.assertEqual(links, [self.LINKS[2], self.LINKS[1], self.LINKS[0]])

    async def test_versao_singular_devolve_o_preferido(self):
        self.use_kitsune(False)
        link = await resolver.resolve_downloadgameps3_link("https://downloadgameps3.net/archives/1")
        self.assertEqual(link, self.LINKS[2])

    async def test_usa_o_kitsune_quando_disponivel(self):
        self.use_kitsune(True)
        self.kitsune.return_value = list(self.LINKS)
        await resolver.resolve_downloadgameps3_links("https://downloadgameps3.net/archives/1")
        self.kitsune.assert_awaited_once()
        self.direct.assert_not_called()

    async def test_cai_no_http_direto_quando_o_kitsune_falha(self):
        self.use_kitsune(True)
        self.kitsune.side_effect = RuntimeError("zen fechado")
        links = await resolver.resolve_downloadgameps3_links("https://downloadgameps3.net/archives/1")
        self.assertEqual(len(links), 3)
        self.direct.assert_awaited_once()

    async def test_erro_menciona_os_dois_caminhos_quando_ambos_falham(self):
        self.use_kitsune(True)
        self.kitsune.side_effect = RuntimeError("zen fechado")
        self.direct.side_effect = RuntimeError("sem links")
        with self.assertRaises(RuntimeError) as ctx:
            await resolver.resolve_downloadgameps3_links("https://downloadgameps3.net/archives/1")
        self.assertIn("zen fechado", str(ctx.exception))
        self.assertIn("sem links", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
