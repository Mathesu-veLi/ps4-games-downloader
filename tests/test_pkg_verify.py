import asyncio
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pkg_verify  # noqa: E402
from pkg_verify import PKG_MAGIC, PkgVerificationError  # noqa: E402

BODY = PKG_MAGIC + b"\0" * (pkg_verify.MIN_PKG_SIZE + 10)


class VerifyPkgTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pkg = self.dir / "jogo.pkg"
        self.pkg.write_bytes(BODY)

    def test_pkg_valido_passa_sem_calcular_hash(self):
        check = pkg_verify.verify_pkg(self.pkg)
        self.assertEqual(check.size, len(BODY))
        self.assertIsNone(check.sha256)

    def test_arquivo_inexistente(self):
        with self.assertRaises(PkgVerificationError):
            pkg_verify.verify_pkg(self.dir / "nao-existe.pkg")

    def test_marcador_aria2_indica_download_incompleto(self):
        (self.dir / "jogo.pkg.aria2").write_bytes(b"x")
        with self.assertRaisesRegex(PkgVerificationError, "incomplete"):
            pkg_verify.verify_pkg(self.pkg)

    def test_marcador_unfinished_indica_download_incompleto(self):
        (self.dir / "jogo.pkg.unfinished").write_bytes(b"x")
        with self.assertRaisesRegex(PkgVerificationError, "incomplete"):
            pkg_verify.verify_pkg(self.pkg)

    def test_arquivo_pequeno_demais(self):
        self.pkg.write_bytes(PKG_MAGIC + b"0")
        with self.assertRaisesRegex(PkgVerificationError, "too small"):
            pkg_verify.verify_pkg(self.pkg)

    def test_cabecalho_invalido(self):
        self.pkg.write_bytes(b"<html>" + b"\0" * pkg_verify.MIN_PKG_SIZE)
        with self.assertRaisesRegex(PkgVerificationError, "invalid header"):
            pkg_verify.verify_pkg(self.pkg)

    def test_hash_esperado_correto(self):
        expected = hashlib.sha256(BODY).hexdigest()
        self.assertEqual(pkg_verify.verify_pkg(self.pkg, expected_sha256=expected.upper()).sha256, expected)

    def test_hash_esperado_incorreto(self):
        with self.assertRaisesRegex(PkgVerificationError, "SHA-256"):
            pkg_verify.verify_pkg(self.pkg, expected_sha256="0" * 64)

    def test_compute_sha256_registra_o_hash(self):
        check = pkg_verify.verify_pkg(self.pkg, compute_sha256=True)
        self.assertEqual(check.sha256, hashlib.sha256(BODY).hexdigest())

    def test_versao_assincrona(self):
        check = asyncio.run(pkg_verify.verify_pkg_async(self.pkg))
        self.assertEqual(check.path, self.pkg)


if __name__ == "__main__":
    unittest.main()
