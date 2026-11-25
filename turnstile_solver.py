"""Resolves the Akirabox Cloudflare Turnstile with a real Chrome, without an open browser.

Replaces Kitsune. patchright (a Playwright fork without automation leaks)
opens the system Chrome with its own profile, loads the Akirabox page, and lets the
page's OWN widget validate, just as Kitsune did in the user's browser. When the widget
does not resolve itself, the click on the box is done with the mouse (movement + click
at coordinates), not inside the iframe. After verification passes, the /download/ link
appears in the DOM and is read from there, along with the session cookies.

Why not inject its own widget: Cloudflare only delivers the token to a widget rendered
on the correct origin and in a browser it considers legitimate. Headless browser,
``--disable-web-security`` and ``window.stop()`` with the body cleared are exactly
the signals it uses to refuse. That is why Chrome runs "with a window" and, on Linux,
inside a virtual display (Xvfb): nothing appears on the screen.
"""

import asyncio
import json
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

# Link wait times (seconds); module-level so tests can zero them.
_AUTO_SOLVE_GRACE = 4.0    # the non-interactive widget usually resolves itself within this deadline
_CLICK_INTERVAL = 6.0      # interval between clicks on the box
_POLL_INTERVAL = 1.0       # interval between DOM reads

# First enabled /download/ link on the page (the button stays disabled until Turnstile passes).
_FIND_LINK_JS_TEMPLATE = """
() => {{
    const re = new RegExp({pattern});
    for (const a of document.querySelectorAll('a[href]')) {{
        if (!re.test(a.href)) continue;
        if (a.getAttribute('aria-disabled') === 'true' || a.hasAttribute('disabled')
            || a.classList.contains('disabled')) continue;
        return a.href;
    }}
    return null;
}}
"""
_AKIRABOX_LINK_PATTERN = r"akirabox\.(?:com|to)/download/"
_VIKINGFILE_LINK_PATTERN = r"/(?:vikingfile\.com|vik1ngf1le\.online)\/(?!f\/)[^\"'<>]*?(?:download|[A-Za-z0-9_-]{8,})/"

# The widget has already returned a token (the hidden Turnstile field was filled).
_TOKEN_READY_JS = """
() => Array.from(document.querySelectorAll('[name="cf-turnstile-response"]'))
    .some(input => input.value)
"""


class TurnstileSolverError(RuntimeError):
    """Error opening the browser or getting the link after Turnstile."""


@dataclass
class BrowserResolution:
    """Direct link read from the real page and the browser's session cookies."""
    url: str
    cookies: dict = field(default_factory=dict)


class _VirtualDisplay:
    """Virtual display (Xvfb) for Chrome to run with a window without showing it on screen."""

    def __init__(self):
        self._process: Optional[asyncio.subprocess.Process] = None
        self.name: Optional[str] = None

    async def start(self) -> Optional[str]:
        """Starts Xvfb and returns the display name (e.g. ':99'), or None if it fails."""
        if not sys.platform.startswith("linux") or not shutil.which("Xvfb"):
            return None
        self._process = await asyncio.create_subprocess_exec(
            "Xvfb", "-displayfd", "1", "-screen", "0", "1366x768x24", "-nolisten", "tcp",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            # Xvfb chooses a free display and writes the number to fd 1 when ready.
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
    """Resolves the Akirabox download link behind Turnstile using patchright."""

    def __init__(
        self,
        headless: bool = False,
        virtual_display: bool = True,
        browser_type: str = "chromium",
        profile_dir: Optional[Path] = None,
        useragent: Optional[str] = None,
        timeout: int = 60,
        max_attempts: int = 6,
        link_pattern: Optional[str] = None,
    ):
        self.headless = headless
        self.virtual_display = virtual_display
        self.browser_type = browser_type
        self.profile_dir = Path(profile_dir) if profile_dir else Path(".browser-profile")
        self.useragent = useragent
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.link_pattern = link_pattern or _AKIRABOX_LINK_PATTERN
        # A persistent profile can only be opened by one Chrome at a time.
        self._lock = asyncio.Lock()

    async def resolve_link(
        self, siteurl: str, link_pattern: Optional[str] = None
    ) -> BrowserResolution:
        """Opens the real page, waits for Turnstile to pass, and returns the /download/ link + cookies.

        Raises:
            TurnstileSolverError: patchright/Chrome missing, or the link did not appear in time.
        """
        pattern = link_pattern or self.link_pattern
        try:
            from patchright.async_api import async_playwright
        except ImportError as exc:
            raise TurnstileSolverError(
                "patchright is not installed. Run: pip install -r requirements.txt "
                "and then: patchright install chrome"
            ) from exc

        async with self._lock:
            started = time.monotonic()
            display = _VirtualDisplay() if (self.virtual_display and not self.headless) else None
            display_name = await display.start() if display else None
            if display and display_name is None and sys.platform.startswith("linux"):
                logger.warning(
                    "Xvfb not found: Chrome will open a real window during "
                    "resolution. Install Xvfb (xorg-server-xvfb or xvfb package) to hide it."
                )

            try:
                async with async_playwright() as playwright:
                    context = await self._launch(playwright, display_name)
                    try:
                        page = context.pages[0] if context.pages else await context.new_page()
                        logger.info(f"Opening the real page in Chrome: {siteurl}")
                        await page.goto(siteurl, wait_until="domcontentloaded", timeout=self.timeout * 1000)

                        link = await self._wait_for_link(page, pattern)
                        if not link:
                            iframe = await self._has_iframe(page)
                            debug = await self._save_debug(page)
                            raise TurnstileSolverError(
                                f"The download link did not appear in {self.timeout}s "
                                f"(Turnstile iframe on page: {'yes' if iframe else 'no'}). "
                                f"Page capture: {debug or 'unavailable'}"
                            )

                        cookies = await self._cookies(context)
                        logger.info(
                            f"Link obtained from the real page in {time.monotonic() - started:.1f}s "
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
                raise TurnstileSolverError(f"Failed to resolve Turnstile in browser: {exc}") from exc
            finally:
                if display:
                    await display.stop()

    async def _launch(self, playwright, display_name: Optional[str]):
        """Opens the persistent context, preferring system Chrome and falling back to Chromium."""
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
                f"Unsupported browser type: {self.browser_type}. Use chrome, msedge or chromium."
            )
        channels.append(None)  # patchright Chromium

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # No extra arguments, no fixed viewport, no custom User-Agent: each
        # of these is an automation signal that Turnstile looks for.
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
                logger.warning(f"Could not open browser ({channel or 'chromium'}): {exc}")
        raise TurnstileSolverError(
            "Could not open Chrome. Install with: patchright install chrome "
            f"(or patchright install chromium). Last error: {last_error}"
        ) from last_error

    async def _wait_for_link(self, page, pattern: Optional[str] = None) -> Optional[str]:
        """Reads the DOM until the /download/ link enables; clicks the box if the widget does not resolve itself."""
        pattern = pattern or self.link_pattern
        now = time.monotonic()
        deadline = now + self.timeout
        next_click = now + _AUTO_SOLVE_GRACE
        clicks = 0
        while time.monotonic() < deadline:
            link = await self._find_link(page, pattern)
            if link:
                return link
            now = time.monotonic()
            if clicks < self.max_attempts and now >= next_click and not await self._token_ready(page):
                if await self._click_widget(page):
                    clicks += 1
                    logger.info(f"Clicked the Turnstile box ({clicks}/{self.max_attempts})")
                next_click = now + _CLICK_INTERVAL
            await asyncio.sleep(_POLL_INTERVAL)
        return await self._find_link(page, pattern)

    async def _find_link(self, page, pattern: Optional[str] = None) -> Optional[str]:
        pattern = pattern or self.link_pattern
        try:
            js = _FIND_LINK_JS_TEMPLATE.format(pattern=json.dumps(pattern))
            return await page.evaluate(js) or None
        except Exception:  # navigation in progress: try again next cycle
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
        """Clicks the Turnstile box with the mouse (the iframe is cross-origin: no internal DOM)."""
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

            # The box is near the left edge of the widget.
            x = box["x"] + min(30.0, box["width"] / 4) + random.uniform(-3, 3)
            y = box["y"] + box["height"] / 2 + random.uniform(-3, 3)
            await page.mouse.move(x - random.uniform(80, 160), y + random.uniform(-60, 60), steps=random.randint(6, 10))
            await page.mouse.move(x, y, steps=random.randint(10, 18))
            await asyncio.sleep(random.uniform(0.15, 0.4))
            await page.mouse.click(x, y)
            return True
        except Exception as exc:
            logger.debug(f"Turnstile click failed: {exc}")
            return False

    async def _cookies(self, context) -> dict:
        """Context cookies in {name: value} format."""
        try:
            return {
                c["name"]: c["value"]
                for c in await context.cookies()
                if c.get("name") and c.get("value")
            }
        except Exception as exc:
            logger.debug(f"Could not read cookies: {exc}")
            return {}

    async def _save_debug(self, page) -> Optional[str]:
        """Saves screenshot and page HTML to LOGS_DIR to diagnose the blockage."""
        try:
            config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
            stem = config.LOGS_DIR / f"akirabox-turnstile-{time.strftime('%d-%m-%Y-%H-%M-%S')}"
            await page.screenshot(path=f"{stem}.png")
            Path(f"{stem}.html").write_text(await page.content(), encoding="utf-8")
            return f"{stem}.png"
        except Exception as exc:
            logger.debug(f"Could not save debug capture: {exc}")
            return None


# Global instance. The parameters stay fixed here on purpose: the Akirabox Turnstile
# only passes reliably with a real, visible Chromium (opened in a virtual display on
# Linux), so there is nothing for the user to adjust.
turnstile_solver = _PatchrightSolver(
    headless=False,
    virtual_display=True,
    browser_type="chromium",
    profile_dir=config.BASE_DIR / ".browser-profile",
    useragent=None,
    timeout=60,
    max_attempts=6,
)
