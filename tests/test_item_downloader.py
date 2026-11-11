"""Fluxo de download de um item: engine, resolução de link e links expirados (com fakes)."""
import asyncio
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:  # o navegador (Kitsune) não é necessário para testar o fluxo
    import kitsune  # noqa: F401
except ImportError:
    stub = types.ModuleType("kitsune")
    stub.tools = types.SimpleNamespace()
    bridge = types.ModuleType("kitsune.bridge_client")
    bridge.BridgeClient = object
    sys.modules.update({"kitsune": stub, "kitsune.bridge_client": bridge})

import config  # noqa: E402
import downloader  # noqa: E402
import fichier_downloader  # noqa: E402
import item_downloader  # noqa: E402
import resolver  # noqa: E402

AKIRABOX = "https://akirabox.to/abc/file"
FICHIER = "https://1fichier.com/?abc123"


class ItemDownloaderTests(unittest.TestCase):
    def setUp(self):
        self.resolve_calls, self.download_calls, self.engine_calls = [], [], []
        self.resolve_results, self.download_results, self.engine_results = [], [], []
        self.patch(item_downloader, "RE_RESOLVE_DELAY", 0)
        self.patch(item_downloader, "RESOLVE_RETRY_DELAY", 0)
        self.patch(item_downloader, "ENGINE_RETRY_DELAY", 0)
        self.patch(config, "FICHIER_DL_USE_ENGINE", True)
        self.patch(config, "FICHIER_DL_PASSWORD", "")
        self.patch(resolver, "resolve_download_url", self.fake_resolve)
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
        self.assertIn("após 4 links", str(ctx.exception))
        self.assertEqual(len(self.resolve_calls), item_downloader.MAX_LINK_ATTEMPTS)

    def test_verificacao_humana_nao_repete(self):
        self.resolve_results = [resolver.ResolverHumanCheckError("captcha")]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item()
        self.assertIn("verificação humana", str(ctx.exception))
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

    def test_senha_do_env_tem_prioridade_sobre_a_da_versao(self):
        self.patch(config, "FICHIER_DL_PASSWORD", "do-env")
        self.engine_results = [Path("/tmp/x/f.pkg")]
        self.run_item(FICHIER, password="DLPSGAME.COM")
        self.assertEqual(self.engine_calls[0]["password"], "do-env")

    def test_engine_repete_falha_passageira_ate_o_limite(self):
        self.engine_results = [RuntimeError("falha qualquer")] * item_downloader.ENGINE_ATTEMPTS
        with self.assertRaises(item_downloader.ItemDownloadError):
            self.run_item(FICHIER)
        self.assertEqual(len(self.engine_calls), item_downloader.ENGINE_ATTEMPTS)

    def test_engine_nao_repete_erro_permanente_nem_de_conexao(self):
        for message in ("Senha incorreta para o arquivo 1fichier", "Name or service not known"):
            self.engine_calls.clear()
            self.engine_results = [RuntimeError(message)] * 3
            with self.assertRaises(item_downloader.ItemDownloadError):
                self.run_item(FICHIER)
            self.assertEqual(len(self.engine_calls), 1, message)

    def test_link_resolvido_para_1fichier_vai_para_o_engine(self):
        self.resolve_results = [self.resolved(url=FICHIER, cookies={})]
        self.engine_results = [Path("/tmp/x/f.pkg")]
        self.run_item("https://downloadgameps3.net/archives/1")
        self.assertEqual(self.engine_calls[0]["url"], FICHIER)
        self.assertEqual(self.download_calls, [])

    def test_sem_engine_1fichier_usa_curl(self):
        self.patch(config, "FICHIER_DL_USE_ENGINE", False)
        self.resolve_results = [self.resolved(url=FICHIER, cookies={})]
        self.download_results = [Path("/tmp/x/f.pkg")]
        self.run_item(FICHIER)
        self.assertTrue(self.download_calls[0]["use_curl"])

    def test_cancelamento_vira_erro_do_item(self):
        cancel = asyncio.Event()
        cancel.set()
        self.resolve_results = [self.resolved()]
        self.download_results = [asyncio.CancelledError()]
        with self.assertRaises(item_downloader.ItemDownloadError) as ctx:
            self.run_item(cancel_event=cancel)
        self.assertIn("cancelado", str(ctx.exception))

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
        self.assertTrue(any("Resolvendo" in m for m in messages))
        self.assertTrue(any("aria2c" in m for m in messages))


if __name__ == "__main__":
    unittest.main()
