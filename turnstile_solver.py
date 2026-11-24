"""Resolve o Cloudflare Turnstile do Akirabox com um Chrome real, sem navegador aberto.

Substitui o Kitsune. O patchright (fork do Playwright sem os vazamentos de automação)
abre o Chrome do sistema com um perfil próprio, carrega a página do Akirabox e deixa o
widget da PRÓPRIA página se validar, do mesmo jeito que o Kitsune fazia no navegador
do usuário. Quando o widget não se resolve sozinho, o clique na caixa é feito com o
mouse (movimento + clique em coordenadas), não dentro do iframe. Passada a verificação,
o link /download/ aparece no DOM e é lido de lá, junto com os cookies da sessão.

Por que não injetar um widget próprio: o Cloudflare só entrega o token a um widget
renderizado na origem certa e num navegador que ele considera legítimo. Navegador
headless, ``--disable-web-security`` e ``window.stop()`` com o body apagado são exatamente
os sinais que ele usa para recusar. Por isso o Chrome roda "com janela" e, no Linux,
dentro de um display virtual (Xvfb): nada aparece na tela.
"""

import asyncio
import logging
import os
import random
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import config

logger = logging.getLogger(__name__)

IFRAME_SELECTOR = "iframe[src*='challenges.cloudflare.com']"

# Tempos (segundos) da espera pelo link; módulo-level para os testes zerarem.
_AUTO_SOLVE_GRACE = 4.0    # o widget não interativo costuma se resolver sozinho nesse prazo
_CLICK_INTERVAL = 6.0      # intervalo entre cliques na caixa
_POLL_INTERVAL = 1.0       # intervalo entre leituras do DOM

# Primeiro link /download/ habilitado da página (o botão fica desabilitado até o Turnstile passar).
_FIND_LINK_JS = """
() => {
    for (const a of document.querySelectorAll('a[href]')) {
        if (!/akirabox\\.(?:com|to)\\/download\\//.test(a.href)) continue;
        if (a.getAttribute('aria-disabled') === 'true' || a.hasAttribute('disabled')
            || a.classList.contains('disabled')) continue;
        return a.href;
    }
    return null;
}
"""

# O widget já devolveu um token (o campo escondido do Turnstile foi preenchido).
_TOKEN_READY_JS = """
() => Array.from(document.querySelectorAll('[name="cf-turnstile-response"]'))
    .some(input => input.value)
"""


class TurnstileSolverError(RuntimeError):
    """Erro ao abrir o navegador ou ao obter o link depois do Turnstile."""


@dataclass
class BrowserResolution:
    """Link direto lido da página real e os cookies da sessão do navegador."""
    url: str
    cookies: dict = field(default_factory=dict)


class _VirtualDisplay:
    """Display virtual (Xvfb) para o Chrome rodar com janela sem mostrá-la na tela."""

    def __init__(self):
        self._process: Optional[asyncio.subprocess.Process] = None
        self.name: Optional[str] = None

    async def start(self) -> Optional[str]:
        """Sobe o Xvfb e devolve o nome do display (ex.: ':99'), ou None se não der."""
        if not sys.platform.startswith("linux") or not shutil.which("Xvfb"):
            return None
        self._process = await asyncio.create_subprocess_exec(
            "Xvfb", "-displayfd", "1", "-screen", "0", "1366x768x24", "-nolisten", "tcp",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            # O Xvfb escolhe um display livre e escreve o número no fd 1 quando está pronto.
            line = await asyncio.wait_for(self._process.stdout.readline(), 10)
        except asyncio.TimeoutError:
            await self.stop()
            return None
        number = line.decode(errors="replace").strip()
        if not number.isdigit():
            await self.stop()
            return None
        self.name = f":{number}"
        return self.name

    async def stop(self) -> None:
        process, self._process = self._process, None
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


class _PatchrightSolver:
    """Resolve o link de download do Akirabox atrás do Turnstile usando o patchright."""

    def __init__(
        self,
        headless: bool = False,
        virtual_display: bool = True,
        browser_type: str = "chromium",
        profile_dir: Optional[Path] = None,
        useragent: Optional[str] = None,
        timeout: int = 60,
        max_attempts: int = 6,
    ):
        self.headless = headless
        self.virtual_display = virtual_display
        self.browser_type = browser_type
        self.profile_dir = Path(profile_dir) if profile_dir else Path(".browser-profile")
        self.useragent = useragent
        self.timeout = timeout
        self.max_attempts = max_attempts
        # Um perfil persistente só pode ser aberto por um Chrome por vez.
        self._lock = asyncio.Lock()

    async def resolve_link(self, siteurl: str) -> BrowserResolution:
        """Abre a página real, espera o Turnstile passar e devolve o link /download/ + cookies.

        Raises:
            TurnstileSolverError: patchright/Chrome ausente, ou o link não apareceu a tempo.
        """
        try:
            from patchright.async_api import async_playwright
        except ImportError as exc:
            raise TurnstileSolverError(
                "patchright não está instalado. Execute: pip install -r requirements.txt "
                "e depois: patchright install chrome"
            ) from exc

        async with self._lock:
            started = time.monotonic()
            display = _VirtualDisplay() if (self.virtual_display and not self.headless) else None
            display_name = await display.start() if display else None
            if display and display_name is None and sys.platform.startswith("linux"):
                logger.warning(
                    "Xvfb não encontrado: o Chrome vai abrir uma janela de verdade durante a "
                    "resolução. Instale o Xvfb (pacote xorg-server-xvfb ou xvfb) para escondê-la."
                )

            try:
                async with async_playwright() as playwright:
                    context = await self._launch(playwright, display_name)
                    try:
                        page = context.pages[0] if context.pages else await context.new_page()
                        logger.info(f"Abrindo a página real no Chrome: {siteurl}")
                        await page.goto(siteurl, wait_until="domcontentloaded", timeout=self.timeout * 1000)

                        link = await self._wait_for_link(page)
                        if not link:
                            iframe = await self._has_iframe(page)
                            debug = await self._save_debug(page)
                            raise TurnstileSolverError(
                                f"O link de download não apareceu em {self.timeout}s "
                                f"(iframe do Turnstile na página: {'sim' if iframe else 'não'}). "
                                f"Captura da página: {debug or 'indisponível'}"
                            )

                        cookies = await self._cookies(context)
                        logger.info(
                            f"Link obtido da página real em {time.monotonic() - started:.1f}s "
                            f"({len(cookies)} cookie(s))"
                        )
                        return BrowserResolution(url=link, cookies=cookies)
                    finally:
                        try:
                            await context.close()
                        except Exception:
                            pass
            except TurnstileSolverError:
                raise
            except Exception as exc:
                raise TurnstileSolverError(f"Falha ao resolver o Turnstile no navegador: {exc}") from exc
            finally:
                if display:
                    await display.stop()

    async def _launch(self, playwright, display_name: Optional[str]):
        """Abre o contexto persistente, preferindo o Chrome do sistema e caindo no Chromium."""
        env = dict(os.environ)
        if display_name:
            env["DISPLAY"] = display_name
            env["XDG_SESSION_TYPE"] = "x11"
            env.pop("WAYLAND_DISPLAY", None)

        channels: list[Optional[str]] = []
        if self.browser_type in ("chrome", "msedge"):
            channels.append(self.browser_type)
        elif self.browser_type != "chromium":
            raise TurnstileSolverError(
                f"Tipo de navegador não suportado: {self.browser_type}. Use chrome, msedge ou chromium."
            )
        channels.append(None)  # Chromium do patchright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # Sem argumentos extras, sem viewport fixo e sem User-Agent próprio: cada um
        # desses é um sinal de automação que o Turnstile procura.
        options: dict = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "no_viewport": True,
            "env": env,
        }
        if self.useragent:
            options["user_agent"] = self.useragent

        last_error: Optional[Exception] = None
        for channel in channels:
            try:
                return await playwright.chromium.launch_persistent_context(channel=channel, **options)
            except Exception as exc:
                last_error = exc
                logger.warning(f"Não consegui abrir o navegador ({channel or 'chromium'}): {exc}")
        raise TurnstileSolverError(
            "Não foi possível abrir o Chrome. Instale com: patchright install chrome "
            f"(ou patchright install chromium). Último erro: {last_error}"
        ) from last_error

    async def _wait_for_link(self, page) -> Optional[str]:
        """Lê o DOM até o link /download/ habilitar; clica na caixa se o widget não se resolver."""
        now = time.monotonic()
        deadline = now + self.timeout
        next_click = now + _AUTO_SOLVE_GRACE
        clicks = 0
        while time.monotonic() < deadline:
            link = await self._find_link(page)
            if link:
                return link
            now = time.monotonic()
            if clicks < self.max_attempts and now >= next_click and not await self._token_ready(page):
                if await self._click_widget(page):
                    clicks += 1
                    logger.info(f"Cliquei na caixa do Turnstile ({clicks}/{self.max_attempts})")
                next_click = now + _CLICK_INTERVAL
            await asyncio.sleep(_POLL_INTERVAL)
        return await self._find_link(page)

    async def _find_link(self, page) -> Optional[str]:
        try:
            return await page.evaluate(_FIND_LINK_JS) or None
        except Exception:  # navegação em andamento: tenta de novo no próximo ciclo
            return None

    async def _token_ready(self, page) -> bool:
        try:
            return bool(await page.evaluate(_TOKEN_READY_JS))
        except Exception:
            return False

    async def _has_iframe(self, page) -> bool:
        try:
            return await page.query_selector(IFRAME_SELECTOR) is not None
        except Exception:
            return False

    async def _click_widget(self, page) -> bool:
        """Clica na caixa do Turnstile com o mouse (o iframe é cross-origin: sem DOM interno)."""
        try:
            frame = await page.query_selector(IFRAME_SELECTOR)
            if frame is None:
                return False
            try:
                await frame.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            box = await frame.bounding_box()
            if not box or box["width"] < 20 or box["height"] < 20:
                return False

            # A caixa fica perto da borda esquerda do widget.
            x = box["x"] + min(30.0, box["width"] / 4) + random.uniform(-3, 3)
            y = box["y"] + box["height"] / 2 + random.uniform(-3, 3)
            await page.mouse.move(x - random.uniform(80, 160), y + random.uniform(-60, 60), steps=random.randint(6, 10))
            await page.mouse.move(x, y, steps=random.randint(10, 18))
            await asyncio.sleep(random.uniform(0.15, 0.4))
            await page.mouse.click(x, y)
            return True
        except Exception as exc:
            logger.debug(f"Clique no Turnstile falhou: {exc}")
            return False

    async def _cookies(self, context) -> dict:
        """Cookies do contexto no formato {nome: valor}."""
        try:
            return {
                c["name"]: c["value"]
                for c in await context.cookies()
                if c.get("name") and c.get("value")
            }
        except Exception as exc:
            logger.debug(f"Não foi possível ler os cookies: {exc}")
            return {}

    async def _save_debug(self, page) -> Optional[str]:
        """Salva captura e HTML da página em LOGS_DIR para diagnosticar o bloqueio."""
        try:
            config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
            stem = config.LOGS_DIR / f"akirabox-turnstile-{time.strftime('%d-%m-%Y-%H-%M-%S')}"
            await page.screenshot(path=f"{stem}.png")
            Path(f"{stem}.html").write_text(await page.content(), encoding="utf-8")
            return f"{stem}.png"
        except Exception as exc:
            logger.debug(f"Não foi possível salvar a captura de depuração: {exc}")
            return None


# Instância global. Os parâmetros ficam fixos aqui de propósito: o Turnstile do
# Akirabox só passa de forma confiável com um Chromium real e visível (aberto em
# um display virtual no Linux), então não há o que ajustar por usuário.
turnstile_solver = _PatchrightSolver(
    headless=False,
    virtual_display=True,
    browser_type="chromium",
    profile_dir=config.BASE_DIR / ".browser-profile",
    useragent=None,
    timeout=60,
    max_attempts=6,
)
