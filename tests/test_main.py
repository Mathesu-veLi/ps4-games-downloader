import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import main  # noqa: E402


class EnvPatchMixin:
    def patch_config(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class ValidateEnvironmentTest(EnvPatchMixin, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dpi = Path(tmp.name) / "DirectPackageInstaller.Desktop"
        self.dpi.write_text("x")
        self.patch_config(
            DIRECT_PACKAGE_INSTALLER_PATH=self.dpi,
            PS4_RPI_ENABLED=False,  # these tests cover the DirectPackageInstaller path
            PS4_IP="10.0.0.5",
            TELEGRAM_BOT_TOKEN="123:abc",
        )
        which = mock.patch("shutil.which", return_value="/usr/bin/x")
        which.start()
        self.addCleanup(which.stop)

    def test_ambiente_completo_nao_tem_problemas(self):
        self.assertEqual(main._validate_environment(), [])

    def test_lista_binarios_ausentes(self):
        with mock.patch("shutil.which", side_effect=lambda b: None if b in ("unrar", "7z") else "/x"):
            problems = main._validate_environment()
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("'unrar'" in p for p in problems))
        self.assertTrue(any("'7z'" in p for p in problems))

    def test_instalador_nao_configurado_ou_inexistente(self):
        for value in (None, self.dpi.parent / "nada"):
            self.patch_config(DIRECT_PACKAGE_INSTALLER_PATH=value)
            problems = main._validate_environment()
            self.assertEqual(len(problems), 1)
            self.assertIn("DIRECT_PACKAGE_INSTALLER_PATH in .env", problems[0])

    def test_rpi_habilitado_nao_exige_o_instalador(self):
        self.patch_config(PS4_RPI_ENABLED=True, DIRECT_PACKAGE_INSTALLER_PATH=None)
        self.assertEqual(main._validate_environment(), [])

    def test_ps4_ip_obrigatorio(self):
        self.patch_config(PS4_IP="")
        self.assertEqual(main._validate_environment(), ["  • PS4_IP not configured in .env"])

    def test_token_ausente_ou_de_exemplo(self):
        for token in ("", "seu_token_telegram_aqui"):
            self.patch_config(TELEGRAM_BOT_TOKEN=token)
            self.assertEqual(len(main._validate_environment()), 1)


class EnvironmentWarningsTest(EnvPatchMixin, unittest.TestCase):
    def test_avisa_quando_falta_o_clone_do_1fichier(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.patch_config(FICHIER_DL_CLI_DIR=Path(tmp) / "nao-existe")
            warnings = main._environment_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn("FICHIER_DL_CLI_DIR", warnings[0])

    def test_sem_avisos_quando_o_clone_existe(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.patch_config(FICHIER_DL_CLI_DIR=Path(tmp))
            self.assertEqual(main._environment_warnings(), [])


class MainEntryTest(EnvPatchMixin, unittest.TestCase):
    def run_main(self, argv, problems=()):
        buffer = io.StringIO()
        with mock.patch.object(sys, "argv", ["main.py", *argv]), \
                mock.patch.object(main, "_validate_environment", return_value=list(problems)), \
                mock.patch.object(main, "_environment_warnings", return_value=[]), \
                mock.patch("logging.basicConfig"), \
                redirect_stdout(buffer):
            main.main()
        return buffer.getvalue()

    def test_ambiente_com_problemas_encerra_com_codigo_1(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_main([], problems=["  • something missing"])
        self.assertEqual(ctx.exception.code, 1)

    def test_sem_argumentos_inicia_o_bot(self):
        with mock.patch("bot.main") as bot_main:
            self.run_main([])
        bot_main.assert_called_once()

    def test_flag_bot_inicia_o_bot(self):
        with mock.patch("bot.main") as bot_main:
            self.run_main(["--bot"])
        bot_main.assert_called_once()

    def test_com_nome_do_jogo_roda_a_cli(self):
        with mock.patch.object(main, "run_cli", mock.Mock(return_value="coro")) as cli, \
                mock.patch("asyncio.run") as run:
            self.run_main(["Bloodborne"])
        cli.assert_called_once_with("Bloodborne")
        run.assert_called_once_with("coro")


if __name__ == "__main__":
    unittest.main()
