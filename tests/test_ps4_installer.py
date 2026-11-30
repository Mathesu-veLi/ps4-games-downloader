import asyncio
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import ps4_installer  # noqa: E402
from pkg_verify import PKG_MAGIC, PkgVerificationError  # noqa: E402


class IsPs4OnlineTest(unittest.TestCase):
    def test_sem_ip_configurado_esta_offline(self):
        with mock.patch.object(config, "PS4_IP", ""), \
                mock.patch("socket.create_connection") as connect:
            self.assertFalse(ps4_installer.is_ps4_online())
        connect.assert_not_called()

    def test_porta_aberta_conta_como_online(self):
        with mock.patch.object(config, "PS4_IP", "10.0.0.5"), \
                mock.patch.object(config, "PS4_PORT", 9090), \
                mock.patch("socket.create_connection") as connect:
            self.assertTrue(ps4_installer.is_ps4_online())
        self.assertEqual(connect.call_args.args[0], ("10.0.0.5", 9090))

    def test_porta_fechada_mas_responde_ao_ping(self):
        with mock.patch.object(config, "PS4_IP", "10.0.0.5"), \
                mock.patch("socket.create_connection", side_effect=socket.timeout), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as ping:
            self.assertTrue(ps4_installer.is_ps4_online())
        self.assertEqual(ping.call_args.args[0][-1], "10.0.0.5")

    def test_sem_porta_e_sem_ping_esta_offline(self):
        with mock.patch.object(config, "PS4_IP", "10.0.0.5"), \
                mock.patch("socket.create_connection", side_effect=ConnectionRefusedError), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=1)):
            self.assertFalse(ps4_installer.is_ps4_online())

    def test_host_e_porta_informados_tem_prioridade(self):
        with mock.patch.object(config, "PS4_IP", "10.0.0.5"), \
                mock.patch("socket.create_connection") as connect:
            ps4_installer.is_ps4_online(host="10.0.0.9", port=1234)
        self.assertEqual(connect.call_args.args[0], ("10.0.0.9", 1234))


class SendPkgTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pkg = self.dir / "jogo.pkg"
        self.pkg.write_bytes(PKG_MAGIC + b"\0" * (2 * 1024 * 1024))
        self.dpi = self.dir / "DirectPackageInstaller.Desktop"
        self.dpi.write_text("#!/bin/sh\n")
        for name, value in (
            ("PS4_RPI_ENABLED", False),  # these tests cover the DirectPackageInstaller path
            ("DIRECT_PACKAGE_INSTALLER_PATH", self.dpi),
            ("PC_IP", "10.0.0.2"),
            ("PS4_IP", "10.0.0.5"),
            ("PS4_PORT", 9090),
            ("DPI_PORT", 8080),
            ("VERIFY_PKG_HASH", False),
        ):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def send(self, returncode=0, pkg=None):
        proc = mock.Mock(returncode=returncode)
        proc.communicate = mock.AsyncMock(return_value=(b"ok", None))
        self.exec = mock.AsyncMock(return_value=proc)
        with mock.patch("asyncio.create_subprocess_exec", self.exec):
            return asyncio.run(ps4_installer.send_pkg_to_ps4(pkg or self.pkg))

    def test_monta_o_comando_do_directpackageinstaller(self):
        self.assertTrue(self.send())
        cmd = list(self.exec.call_args.args)
        self.assertEqual(cmd[0], str(self.dpi))
        self.assertEqual(cmd[cmd.index("-Server") + 1], "10.0.0.2")
        self.assertEqual(cmd[cmd.index("-PS4") + 1], "10.0.0.5")
        self.assertEqual(cmd[cmd.index("-Port") + 1], "9090")
        self.assertEqual(cmd[cmd.index("-DPIPort") + 1], "8080")
        self.assertEqual(cmd[-2:], ["-Proxy", str(self.pkg.resolve())])

    def test_retorno_diferente_de_zero_vira_false(self):
        self.assertFalse(self.send(returncode=1))

    def test_pkg_inexistente(self):
        with self.assertRaises(FileNotFoundError):
            self.send(pkg=self.dir / "nao-existe.pkg")

    def test_instalador_nao_configurado(self):
        with mock.patch.object(config, "DIRECT_PACKAGE_INSTALLER_PATH", None):
            with self.assertRaisesRegex(FileNotFoundError, "is not configured"):
                self.send()

    def test_instalador_inexistente(self):
        with mock.patch.object(config, "DIRECT_PACKAGE_INSTALLER_PATH", self.dir / "nada"):
            with self.assertRaisesRegex(FileNotFoundError, "not found"):
                self.send()

    def test_pkg_invalido_nao_chega_a_executar_o_instalador(self):
        self.pkg.write_bytes(b"<html>" + b"\0" * (2 * 1024 * 1024))
        with self.assertRaises(PkgVerificationError):
            self.send()
        self.exec.assert_not_called()

    def test_download_incompleto_nao_e_enviado(self):
        (self.dir / "jogo.pkg.aria2").write_bytes(b"x")
        with self.assertRaises(PkgVerificationError):
            self.send()
        self.exec.assert_not_called()


if __name__ == "__main__":
    unittest.main()
