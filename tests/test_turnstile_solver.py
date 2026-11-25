import asyncio
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import turnstile_solver  # noqa: E402
from turnstile_solver import TurnstileSolverError, _PatchrightSolver  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class FakePage:
    """Fake page: the link appears after ``appear_after`` DOM reads."""

    def __init__(self, appear_after=None, token_ready=False, iframe_box=None):
        self.appear_after = appear_after
        self.token_ready = token_ready
        self.iframe_box = iframe_box
        self.reads = 0
        self.clicks = []
        self.moves = []
        self.mouse = self

    async def evaluate(self, script):
        if script is turnstile_solver._TOKEN_READY_JS:
            return self.token_ready
        self.reads += 1
        if self.appear_after is not None and self.reads > self.appear_after:
            return "https://akirabox.to/download/abc"
        return None

    async def query_selector(self, selector):
        if self.iframe_box is None:
            return None
        box = self.iframe_box

        class Frame:
            async def scroll_into_view_if_needed(self, timeout=None):
                pass

            async def bounding_box(self):
                return box

        return Frame()

    async def move(self, x, y, steps=1):
        self.moves.append((x, y))

    async def click(self, x, y):
        self.clicks.append((x, y))


class WaitForLinkTest(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(turnstile_solver, "_AUTO_SOLVE_GRACE", 0.0),
            mock.patch.object(turnstile_solver, "_CLICK_INTERVAL", 0.0),
            mock.patch.object(turnstile_solver, "_POLL_INTERVAL", 0.0),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_devolve_o_link_assim_que_o_widget_se_resolve_sozinho(self):
        page = FakePage(appear_after=2, token_ready=True)
        solver = _PatchrightSolver(timeout=5)
        self.assertEqual(run(solver._wait_for_link(page)), "https://akirabox.to/download/abc")
        self.assertEqual(page.clicks, [])  # token ready: no need to click

    def test_clica_na_caixa_quando_o_widget_nao_se_resolve(self):
        page = FakePage(appear_after=3, iframe_box={"x": 100, "y": 200, "width": 300, "height": 65})
        solver = _PatchrightSolver(timeout=5)
        self.assertEqual(run(solver._wait_for_link(page)), "https://akirabox.to/download/abc")
        self.assertGreaterEqual(len(page.clicks), 1)
        x, y = page.clicks[0]
        self.assertTrue(100 <= x <= 140)  # perto da borda esquerda, onde fica a caixa
        self.assertTrue(225 <= y <= 240)  # no meio da altura do widget

    def test_respeita_o_maximo_de_cliques(self):
        page = FakePage(iframe_box={"x": 0, "y": 0, "width": 300, "height": 65})
        solver = _PatchrightSolver(timeout=0.05, max_attempts=2)
        with mock.patch.object(turnstile_solver.random, "uniform", return_value=0.0):
            self.assertIsNone(run(solver._wait_for_link(page)))
        self.assertEqual(len(page.clicks), 2)

    def test_nao_clica_quando_nao_ha_iframe(self):
        page = FakePage()
        solver = _PatchrightSolver(timeout=0.05)
        self.assertIsNone(run(solver._wait_for_link(page)))
        self.assertEqual(page.clicks, [])

    def test_ignora_widget_pequeno_demais(self):
        page = FakePage(iframe_box={"x": 0, "y": 0, "width": 0, "height": 0})
        self.assertFalse(run(_PatchrightSolver()._click_widget(page)))


class LinkPatternTest(unittest.TestCase):
    AKIRABOX_DOWNLOAD = "https://akirabox.com/download/e1.AbC-_123/%5BX%5D.rar"
    AKIRABOX_PAGE = "https://akirabox.to/qLQ36WxrEz19/file"
    VIKINGFILE_DIRECT = "https://vikingfile.com/d/TkCsBcsowT/B_16275_v1.00.rar"
    VIKINGFILE_PAGE = "https://vikingfile.com/f/fTILdldW80"

    def test_akirabox_casa_com_o_link_de_download(self):
        pattern = turnstile_solver._AKIRABOX_LINK_PATTERN
        self.assertTrue(re.search(pattern, self.AKIRABOX_DOWNLOAD))
        self.assertTrue(re.search(pattern, self.AKIRABOX_DOWNLOAD.replace(".com", ".to")))

    def test_akirabox_ignora_a_pagina_do_arquivo(self):
        self.assertFalse(re.search(turnstile_solver._AKIRABOX_LINK_PATTERN, self.AKIRABOX_PAGE))

    def test_vikingfile_casa_com_o_link_direto_e_ignora_a_pagina(self):
        pattern = turnstile_solver._VIKINGFILE_LINK_PATTERN
        self.assertTrue(re.search(pattern, self.VIKINGFILE_DIRECT))
        self.assertFalse(re.search(pattern, self.VIKINGFILE_PAGE))

    def test_solver_usa_o_padrao_do_akirabox_por_padrao(self):
        self.assertEqual(_PatchrightSolver().link_pattern, turnstile_solver._AKIRABOX_LINK_PATTERN)

    def test_find_link_envia_o_padrao_ao_navegador(self):
        scripts = []

        class Recorder:
            async def evaluate(self, script):
                scripts.append(script)
                return "https://akirabox.com/download/x"

        solver = _PatchrightSolver(link_pattern="padrao-do-solver")
        self.assertEqual(run(solver._find_link(Recorder())), "https://akirabox.com/download/x")
        self.assertEqual(run(solver._find_link(Recorder(), "padrao-explicito")), "https://akirabox.com/download/x")
        self.assertIn('"padrao-do-solver"', scripts[0])
        self.assertIn('"padrao-explicito"', scripts[1])


class LaunchTest(unittest.TestCase):
    def _playwright(self, falhas):
        """Fake Playwright: raises an error for the channels in ``failures``."""
        chamadas = []

        class Chromium:
            async def launch_persistent_context(self, channel=None, **options):
                chamadas.append((channel, options))
                if channel in falhas:
                    raise RuntimeError(f"{channel} not installed")
                return "contexto"

        class Playwright:
            chromium = Chromium()

        return Playwright(), chamadas

    def test_cai_no_chromium_quando_o_chrome_nao_esta_instalado(self):
        playwright, chamadas = self._playwright(falhas={"chrome"})
        with mock.patch.object(Path, "mkdir"):
            solver = _PatchrightSolver(browser_type="chrome")
            self.assertEqual(run(solver._launch(playwright, None)), "contexto")
        self.assertEqual([c for c, _ in chamadas], ["chrome", None])

    def test_erro_orienta_a_instalar_o_navegador(self):
        playwright, _ = self._playwright(falhas={"chrome", None})
        with mock.patch.object(Path, "mkdir"):
            with self.assertRaises(TurnstileSolverError) as ctx:
                run(_PatchrightSolver(browser_type="chrome")._launch(playwright, None))
        self.assertIn("patchright install chrome", str(ctx.exception))

    def test_rejeita_tipo_de_navegador_desconhecido(self):
        playwright, _ = self._playwright(falhas=set())
        with self.assertRaises(TurnstileSolverError):
            run(_PatchrightSolver(browser_type="firefox")._launch(playwright, None))

    def test_display_virtual_vai_para_o_ambiente_e_tira_o_wayland(self):
        playwright, chamadas = self._playwright(falhas=set())
        with mock.patch.object(Path, "mkdir"), mock.patch.dict(
            "os.environ", {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
        ):
            run(_PatchrightSolver(browser_type="chromium")._launch(playwright, ":99"))
        env = chamadas[0][1]["env"]
        self.assertEqual(env["DISPLAY"], ":99")
        self.assertNotIn("WAYLAND_DISPLAY", env)

    def test_nao_envia_sinais_de_automacao(self):
        playwright, chamadas = self._playwright(falhas=set())
        with mock.patch.object(Path, "mkdir"):
            run(_PatchrightSolver(browser_type="chromium")._launch(playwright, None))
        options = chamadas[0][1]
        self.assertNotIn("args", options)
        self.assertNotIn("user_agent", options)
        self.assertTrue(options["no_viewport"])
        self.assertFalse(options["headless"])


if __name__ == "__main__":
    unittest.main()
