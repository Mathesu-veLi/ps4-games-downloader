import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import item_already_downloaded  # noqa: E402


class ItemAlreadyDownloadedTest(unittest.TestCase):
    def test_jogo_base_ignora_update_e_dlc(self):
        self.assertFalse(item_already_downloaded("Jogo Base", ["jogo-update-1.09.pkg", "jogo-dlc1.pkg"]))
        self.assertTrue(item_already_downloaded("Jogo Base", ["jogo-update-1.09.pkg", "jogo.pkg"]))

    def test_update_exige_pkg_de_update(self):
        self.assertTrue(item_already_downloaded("Update 1.09", ["jogo-update-1.09.pkg"]))
        self.assertFalse(item_already_downloaded("Update 1.09", ["jogo.pkg"]))

    def test_um_unico_dlc_baixado_nao_pula_os_demais(self):
        pkgs = ["jogo.pkg", "jogo-dlc-heist.pkg"]
        self.assertTrue(item_already_downloaded("DLC 1", pkgs))
        self.assertFalse(item_already_downloaded("DLC 2", pkgs))
        self.assertFalse(item_already_downloaded("DLC 3", pkgs))

    def test_dlcs_baixados_cobrem_ate_o_numero_de_pkgs(self):
        pkgs = ["a-dlc1.pkg", "a-dlc2.pkg"]
        self.assertTrue(item_already_downloaded("DLC 1", pkgs))
        self.assertTrue(item_already_downloaded("DLC 2", pkgs))
        self.assertFalse(item_already_downloaded("DLC 3", pkgs))

    def test_dlc_sem_pkg_de_dlc_nao_conta_como_baixado(self):
        self.assertFalse(item_already_downloaded("DLC 1", ["jogo.pkg", "jogo-update.pkg"]))

    def test_dlc_sem_numero_conta_com_qualquer_pkg_de_dlc(self):
        self.assertTrue(item_already_downloaded("DLC", ["jogo-dlc.pkg"]))


if __name__ == "__main__":
    unittest.main()
