"""Item download flow: engine, link resolution and expired links (with fakes)."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import downloader  # noqa: E402
import fichier_downloader  # noqa: E402
import item_downloader  # noqa: E402
import resolver  # noqa: E402

AKIRABOX = "https://akirabox.to/abc/file"
FICHIER = "https://1fichier.com/?abc123"
VIKING = "https://vikingfile.com/f/fTILdldW80"
PAGE = "https://downloadgameps3.net/archives/1"


class ItemDownloaderTests(unittest.TestCase):
    def setUp(self):
        self.resolve_calls, self.download_calls, self.engine_calls = [], [], []
        self.resolve_results, self.download_results, self.engine_results = [], [], []
        self.aggregator_calls, self.aggregator_results = [], []
        self.patch(item_downloader, "RE_RESOLVE_DELAY", 0)
        self.patch(item_downloader, "RESOLVE_RETRY_DELAY", 0)
        self.patch(item_downloader, "ENGINE_RETRY_DELAY", 0)
        self.patch(resolver, "resolve_download_url", self.fake_resolve)
        self.patch(resolver, "resolve_downloadgameps3_links", self.fake_aggregator)
        self.patch(downloader, "download_file", self.fake_download)
        self.patch(fichier_downloader, "download_1fichier_file", self.fake_engine)

    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    async def fake_resolve(self, url, **kwargs):
        self.resolve_calls.append(url)
        result = self.resolve_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_aggregator(self, url, **kwargs):
        self.aggregator_calls.append(url)
        result = self.aggregator_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_download(self, **kwargs):
        self.download_calls.append(kwargs)
        result = self.download_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    async def fake_engine(self, **kwargs):
        self.engine_calls.append(kwargs)
        result = self.engine_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def run_item(self, url=AKIRABOX, **kwargs):
        return asyncio.run(item_downloader.download_item(url, Path("/tmp/x"), item_name="DLC", **kwargs))

    @staticmethod
    def resolved(url="https://akirabox.com/download/tok/f.pkg", cookies=None):
        return resolver.ResolvedDownload(url=url, cookies=cookies or {"_ga": "1"})

    def test_akirabox_baixa_com_o_link_resolvido_e_os_cookies(self):
        self.resolve_results = [self.resolved()]
        self.download_results = [Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(), Path("/tmp/x/f.pkg"))
        self.assertEqual(self.download_calls[0]["cookies"], {"_ga": "1"})
        self.assertFalse(self.download_calls[0]["use_curl"])

    def test_link_expirado_resolve_um_novo_e_continua(self):
        expired = downloader.LinkExpiredError("expirou", tool="curl", http_status=403)
        self.resolve_results = [self.resolved(), self.resolved(), self.resolved()]
        self.download_results = [expired, expired, Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(), Path("/tmp/x/f.pkg"))
        self.assertEqual(len(self.resolve_calls), 3)

    def test_link_sempre_expirado_desiste_apos_o_limite_de_links(self):
        expired = downloader.LinkExpiredError("expirou", tool="curl", http_status=403)
        self.resolve_results = [self.resolved() for _ in range(item_downloader.MAX_LINK_ATTEMPTS)]
        self.download_results = [expired] * item_downloader.MAX_LINK_ATTEMPTS
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item()
        self.assertIn("after 4 links", str(ctx.exception))
        self.assertEqual(len(self.resolve_calls), item_downloader.MAX_LINK_ATTEMPTS)

    def test_verificacao_humana_nao_repete(self):
        self.resolve_results = [resolver.ResolverHumanCheckError("captcha")]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item()
        self.assertIn("human verification", str(ctx.exception))
        self.assertEqual(len(self.resolve_calls), 1)

    def test_erro_do_downloader_nao_refaz_a_resolucao(self):
        self.resolve_results = [self.resolved()]
        self.download_results = [downloader.DownloadError("aria2c e curl falharam")]
        with self.assertRaises(item_downloader.ItemDownloadError):
            self.run_item()
        self.assertEqual(len(self.resolve_calls), 1)

    def test_falha_ao_resolver_tenta_de_novo(self):
        self.resolve_results = [RuntimeError("navegador travou"), self.resolved()]
        self.download_results = [Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(), Path("/tmp/x/f.pkg"))
        self.assertEqual(len(self.resolve_calls), 2)

    def test_1fichier_usa_o_engine_com_a_senha_da_versao(self):
        self.engine_results = [Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(FICHIER, password="DLPSGAME.COM"), Path("/tmp/x/f.pkg"))
        self.assertEqual(self.engine_calls[0]["password"], "DLPSGAME.COM")
        self.assertEqual(self.resolve_calls, [])

    def test_engine_repete_falha_passageira_ate_o_limite(self):
        self.engine_results = [RuntimeError("falha qualquer")] * item_downloader.ENGINE_ATTEMPTS
        with self.assertRaises(item_downloader.ItemDownloadError):
            self.run_item(FICHIER)
        self.assertEqual(len(self.engine_calls), item_downloader.ENGINE_ATTEMPTS)

    def test_engine_nao_repete_erro_permanente_nem_de_conexao(self):
        for message in ("Incorrect password for the 1fichier file", "Name or service not known"):
            self.engine_calls.clear()
            self.engine_results = [RuntimeError(message)] * 3
            with self.assertRaises(item_downloader.ItemDownloadError):
                self.run_item(FICHIER)
            self.assertEqual(len(self.engine_calls), 1, message)

    def test_pagina_do_downloadgameps3_com_1fichier_vai_para_o_engine(self):
        self.aggregator_results = [[FICHIER]]
        self.engine_results = [Path("/tmp/x/f.pkg")]
        self.run_item(PAGE)
        self.assertEqual(self.engine_calls[0]["url"], FICHIER)
        self.assertEqual(self.download_calls, [])
        self.assertEqual(self.resolve_calls, [])

    def test_link_morto_nao_gera_um_novo_link(self):
        dead = downloader.LinkDeadError("sumiu do CDN", tool="curl", http_status=404)
        self.resolve_results = [self.resolved()]
        self.download_results = [dead]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item()
        self.assertIn("sumiu do CDN", str(ctx.exception))
        self.assertEqual(len(self.resolve_calls), 1)
        self.assertEqual(len(self.download_calls), 1)

    def test_link_morto_tenta_o_mirror_alternativo(self):
        dead = downloader.LinkDeadError("sumiu do CDN", tool="curl", http_status=404)
        self.resolve_results = [self.resolved(), self.resolved(url="https://vikingfile.com/d/tok/f.pkg")]
        self.download_results = [dead, Path("/tmp/x/f.pkg")]
        messages = []
        self.assertEqual(self.run_item(fallback_urls=[VIKING], notify=messages.append), Path("/tmp/x/f.pkg"))
        self.assertEqual(self.resolve_calls, [AKIRABOX, VIKING])
        self.assertTrue(any("another" in m for m in messages))

    def test_mirror_1fichier_usa_o_engine(self):
        dead = downloader.LinkDeadError("sumiu do CDN", tool="curl", http_status=404)
        self.resolve_results = [self.resolved()]
        self.download_results = [dead]
        self.engine_results = [Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(fallback_urls=[FICHIER], password="DLPSGAME.COM"), Path("/tmp/x/f.pkg"))
        self.assertEqual(self.engine_calls[0]["url"], FICHIER)
        self.assertEqual(self.engine_calls[0]["password"], "DLPSGAME.COM")

    def test_erro_do_downloader_num_mirror_nao_impede_o_proximo(self):
        self.resolve_results = [self.resolved(), self.resolved()]
        self.download_results = [downloader.DownloadError("aria2c e curl falharam"), Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(fallback_urls=[VIKING]), Path("/tmp/x/f.pkg"))

    def test_link_expirado_continua_gerando_novo_link_na_mesma_fonte_antes_de_trocar(self):
        expired = downloader.LinkExpiredError("expirou", tool="curl", http_status=403)
        self.resolve_results = [self.resolved(), self.resolved()]
        self.download_results = [expired, Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(fallback_urls=[VIKING]), Path("/tmp/x/f.pkg"))
        self.assertEqual(self.resolve_calls, [AKIRABOX, AKIRABOX])

    def test_todos_os_mirrors_mortos_informa_a_contagem(self):
        dead = downloader.LinkDeadError("sumiu do CDN", tool="curl", http_status=404)
        self.resolve_results = [self.resolved(), self.resolved()]
        self.download_results = [dead, dead]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item(fallback_urls=[VIKING])
        self.assertIn("all 2 sources failed", str(ctx.exception))

    def test_mirror_repetido_nao_e_tentado_duas_vezes(self):
        dead = downloader.LinkDeadError("sumiu do CDN", tool="curl", http_status=404)
        self.resolve_results = [self.resolved()]
        self.download_results = [dead]
        with self.assertRaises(item_downloader.ItemDownloadError):
            self.run_item(fallback_urls=[AKIRABOX])
        self.assertEqual(len(self.resolve_calls), 1)

    def test_pagina_do_downloadgameps3_tenta_os_hosts_em_ordem(self):
        dead = downloader.LinkDeadError("sumiu do CDN", tool="curl", http_status=404)
        self.aggregator_results = [[AKIRABOX, VIKING]]
        self.resolve_results = [self.resolved(), self.resolved(url="https://vikingfile.com/d/tok/f.pkg")]
        self.download_results = [dead, Path("/tmp/x/f.pkg")]
        self.assertEqual(self.run_item(PAGE), Path("/tmp/x/f.pkg"))
        self.assertEqual(self.resolve_calls, [AKIRABOX, VIKING])
        self.assertEqual(self.aggregator_calls, [PAGE])

    def test_pagina_do_downloadgameps3_so_e_lida_quando_chega_a_vez_dela(self):
        self.resolve_results = [self.resolved()]
        self.download_results = [Path("/tmp/x/f.pkg")]
        self.run_item(AKIRABOX, fallback_urls=[PAGE])
        self.assertEqual(self.aggregator_calls, [])

    def test_falha_ao_listar_a_pagina_vira_erro_do_item(self):
        self.aggregator_results = [RuntimeError("sem links")]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item(PAGE)
        self.assertIn("resolution failed: sem links", str(ctx.exception))

    def test_verificacao_humana_na_pagina_do_downloadgameps3(self):
        self.aggregator_results = [resolver.ResolverHumanCheckError("captcha")]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item(PAGE)
        self.assertIn("human verification", str(ctx.exception))

    def test_cancelamento_nao_tenta_o_proximo_mirror(self):
        cancel = asyncio.Event()
        self.resolve_results = [self.resolved()]
        self.download_results = [asyncio.CancelledError()]
        cancel.set()
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item(fallback_urls=[VIKING], cancel_event=cancel)
        self.assertIn("canceled", str(ctx.exception))
        self.assertEqual(self.resolve_calls, [])

    def test_cancelamento_vira_erro_do_item(self):
        cancel = asyncio.Event()
        cancel.set()
        self.resolve_results = [self.resolved()]
        self.download_results = [asyncio.CancelledError()]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item(cancel_event=cancel)
        self.assertIn("canceled", str(ctx.exception))

    def test_cancelamento_real_da_tarefa_nao_e_engolido(self):
        self.resolve_results = [self.resolved()]
        self.download_results = [asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            self.run_item(cancel_event=asyncio.Event())

    def test_notify_recebe_as_etapas(self):
        messages = []
        self.resolve_results = [self.resolved()]
        self.download_results = [Path("/tmp/x/f.pkg")]
        self.run_item(notify=messages.append)
        self.assertTrue(any("Resolving" in m for m in messages))
        self.assertTrue(any("aria2c" in m for m in messages))


if __name__ == "__main__":
    unittest.main()
