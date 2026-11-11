"""Testes do fichier_downloader com um engine falso (o clone real do 1fichier-dl é opcional)."""
import asyncio
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import fichier_downloader  # noqa: E402  (precisa importar sem o clone)

ENGINE_STUB = textwrap.dedent('''
    from abc import ABC, abstractmethod
    from pathlib import Path

    class DownloadReporter(ABC):
        @abstractmethod
        def on_status(self, message): ...
        @abstractmethod
        def on_progress(self, downloaded, total, speed): ...
        @abstractmethod
        def on_complete(self, result): ...

    class DownloadError(Exception): ...
    class PasswordRequired(DownloadError): ...
    class IncorrectPassword(DownloadError): ...
    class LinkUnavailable(DownloadError): ...
    class DestinationExists(DownloadError): ...
    class RateLimited(DownloadError): ...

    class DownloadResult:
        def __init__(self, path, size, elapsed):
            self.path, self.size, self.elapsed = path, size, elapsed

    def normalize_link(url):
        return url

    class Downloader:
        def __init__(self, output_dir, timeout, reporter, **options):
            self.output_dir, self.reporter = output_dir, reporter

        def download(self, url, filename=None):
            path = Path(self.output_dir) / (filename or "arquivo.pkg")
            path.write_bytes(b"x" * 2048)
            self.reporter.on_progress(1024, 2048, 512.0)
            self.reporter.on_progress(2048, 2048, 512.0)
            result = DownloadResult(str(path), 2048, 0.1)
            self.reporter.on_complete(result)
            return result
''')


class FichierDownloaderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(setattr, config, "FICHIER_DL_CLI_DIR", config.FICHIER_DL_CLI_DIR)
        self.addCleanup(setattr, fichier_downloader, "_engine", None)
        self.addCleanup(setattr, sys, "path", list(sys.path))
        self.addCleanup(sys.modules.pop, "core.download.engine", None)
        self.addCleanup(sys.modules.pop, "core.download", None)
        self.addCleanup(sys.modules.pop, "core", None)
        fichier_downloader._engine = None

    def use_stub_engine(self) -> Path:
        cli = self.root / "1fichier-dl"
        (cli / "core" / "download").mkdir(parents=True)
        (cli / "core" / "__init__.py").write_text("")
        (cli / "core" / "download" / "__init__.py").write_text("")
        (cli / "core" / "download" / "engine.py").write_text(ENGINE_STUB)
        config.FICHIER_DL_CLI_DIR = cli
        return cli

    def download(self, **kwargs):
        return asyncio.run(fichier_downloader.download_1fichier_file(
            "https://1fichier.com/?abc", output_dir=self.root / "out", custom_filename="jogo.pkg", **kwargs))

    def test_importar_o_modulo_nao_exige_o_clone_do_1fichier_dl(self):
        config.FICHIER_DL_CLI_DIR = self.root / "nao-existe"
        with self.assertRaises(RuntimeError) as ctx:
            self.download()
        self.assertIn("nao-existe", str(ctx.exception))
        self.assertIn("git clone", str(ctx.exception))

    def test_baixa_com_o_engine_quando_o_clone_existe(self):
        self.use_stub_engine()
        path = self.download()
        self.assertEqual(path.name, "jogo.pkg")
        self.assertEqual(path.stat().st_size, 2048)

    def test_callback_assincrono_do_bot_roda_no_loop_mesmo_com_engine_em_thread(self):
        self.use_stub_engine()
        calls = []

        async def on_progress(percent, speed, eta, downloaded, total, tool_name):
            calls.append((percent, speed, downloaded, total, tool_name))

        self.download(progress_callback=on_progress)
        self.assertTrue(calls, "o progresso nunca chegou ao callback assíncrono")
        self.assertEqual(calls[-1][0], 100)
        self.assertEqual(calls[-1][4], "1fichier-dl")

    def test_progresso_chega_em_unidades_legiveis(self):
        self.use_stub_engine()
        calls = []

        async def on_progress(percent, speed, eta, downloaded, total, tool_name):
            calls.append((speed, downloaded, total))

        self.download(progress_callback=on_progress)
        self.assertEqual(calls[-1], ("512B", "2.0KiB", "2.0KiB"))


if __name__ == "__main__":
    unittest.main()
