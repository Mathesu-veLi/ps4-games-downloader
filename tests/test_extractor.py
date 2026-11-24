import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import extractor  # noqa: E402

PASSWORD = "DLPSGAME.COM"


class FakeProc:
    def __init__(self, returncode=0, err=b""):
        self.returncode = returncode
        self._err = err

    async def communicate(self):
        return b"", self._err


class ExtractorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.archive = self.dir / "game.part1.rar"
        self.archive.write_bytes(b"rar")
        self.calls: list[list[str]] = []
        self.results: list[FakeProc] = []
        self.create_pkg = True

    async def fake_exec(self, *cmd, **kwargs):
        self.calls.append(list(cmd))
        proc = self.results.pop(0)
        if proc.returncode == 0 and self.create_pkg:
            (self.dir / "game.pkg").write_bytes(b"pkg")
        return proc

    def extract(self, path=None, password=PASSWORD):
        with mock.patch("asyncio.create_subprocess_exec", self.fake_exec):
            return asyncio.run(extractor.extract_and_cleanup(path or self.archive, password))

    def test_pkg_direto_nao_precisa_extrair(self):
        pkg = self.dir / "direto.pkg"
        pkg.write_bytes(b"x")
        self.assertEqual(self.extract(pkg), [pkg])
        self.assertEqual(self.calls, [])

    def test_arquivo_inexistente(self):
        with self.assertRaises(FileNotFoundError):
            self.extract(self.dir / "nao-existe.rar")

    def test_rar_usa_unrar_com_a_senha_e_apaga_o_compactado(self):
        self.results = [FakeProc(0)]
        pkgs = self.extract()
        self.assertEqual([p.name for p in pkgs], ["game.pkg"])
        self.assertEqual(self.calls[0][0], "unrar")
        self.assertIn(f"-p{PASSWORD}", self.calls[0])
        self.assertFalse(self.archive.exists())

    def test_se_unrar_falha_tenta_7z(self):
        self.results = [FakeProc(1, b"error"), FakeProc(0)]
        self.extract()
        self.assertEqual([c[0] for c in self.calls], ["unrar", "7z"])

    def test_zip_vai_direto_para_7z(self):
        zipped = self.dir / "game.zip"
        zipped.write_bytes(b"zip")
        self.results = [FakeProc(0)]
        self.extract(zipped)
        self.assertEqual([c[0] for c in self.calls], ["7z"])
        self.assertFalse(zipped.exists())

    def test_falha_do_7z_vira_erro(self):
        self.results = [FakeProc(1), FakeProc(2, b"wrong password")]
        with self.assertRaisesRegex(RuntimeError, "wrong password"):
            self.extract()
        self.assertTrue(self.archive.exists())  # does not delete if extraction failed

    def test_sem_pkg_depois_de_extrair(self):
        self.create_pkg = False
        self.results = [FakeProc(0)]
        with self.assertRaises(FileNotFoundError):
            self.extract()

    def test_sem_senha_nao_passa_p_vazio(self):
        self.results = [FakeProc(1), FakeProc(0)]
        self.extract(password=None)
        unrar, seven = self.calls
        self.assertIn("-p-", unrar)
        self.assertFalse([a for a in seven if a.startswith("-p")])

    def test_log_nao_expoe_a_senha(self):
        self.results = [FakeProc(1), FakeProc(0)]
        with self.assertLogs("extractor", level="INFO") as logs:
            self.extract()
        output = "\n".join(logs.output)
        self.assertNotIn(PASSWORD, output)
        self.assertIn("-p***", output)


class MaskPasswordTest(unittest.TestCase):
    def test_mascara_apenas_o_argumento_de_senha(self):
        cmd = ["unrar", "x", "-pSECRET", "-o+", "file.rar"]
        self.assertEqual(extractor._mask_password(cmd), "unrar x -p*** -o+ file.rar")

    def test_p_menos_nao_e_senha(self):
        self.assertEqual(extractor._mask_password(["unrar", "-p-"]), "unrar -p-")


if __name__ == "__main__":
    unittest.main()
