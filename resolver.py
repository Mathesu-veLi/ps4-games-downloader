import asyncio
import html as html_lib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

import config
import fichier_downloader
from downloader import mask_url
from fastforward import resolve_shortlink
from turnstile_solver import _VIKINGFILE_LINK_PATTERN, TurnstileSolverError, turnstile_solver

# Kitsune is only imported when it is actually going to be used, so the bot works
# even without the Kitsune package/browser installed.
try:
    from kitsune import tools  # type: ignore
    from kitsune.bridge_client import BridgeClient  # type: ignore
    _KITSUNE_AVAILABLE = True
except Exception:  # pragma: no cover - Kitsune may not be installed
    tools = None  # type: ignore
    BridgeClient = None  # type: ignore
    _KITSUNE_AVAILABLE = False

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class ResolverHumanCheckError(RuntimeError):
    """The page requires a human check (CAPTCHA/Turnstile) that cannot be automated."""


@dataclass
class ResolvedDownload:
    """Result of a download resolution.

    For Akirabox links with resolved Turnstile, the download is done
    directly by the browser (Kitsune/Zen) and the file path is in
    ``downloaded_path``. For other links, only ``url`` is filled.
    """
    url: str
    cookies: dict = field(default_factory=dict)
    downloaded_path: Optional[Path] = None


def _ensure_kitsune():
    if not _KITSUNE_AVAILABLE:
        raise RuntimeError("Kitsune is not installed/available in this environment.")
    if not hasattr(tools, "client") or tools.client is None:
        tools.client = BridgeClient()


def _page_links(tab_id: int) -> list[dict]:
    """Real DOM links (href + text). Does not use snapshot, which is truncated at 12k."""
    try:
        res = tools.browser_links(tab_id=tab_id)
    except Exception as exc:
        logger.debug(f"Failed to read links from tab {tab_id}: {exc}")
        return []
    if not res.get("ok", True):
        logger.debug(f"browser_links failed: {res}")
        return []
    return [link for link in (res.get("links") or []) if isinstance(link, dict)]


def _page_text(tab_id: int) -> str:
    try:
        res = tools.browser_page_text(tab_id=tab_id)
    except Exception as exc:
        logger.debug(f"Failed to read text from tab {tab_id}: {exc}")
        return ""
    return res.get("text", "") or ""


def _needs_human_check(tab_id: int) -> Optional[dict]:
    """Returns the CAPTCHA/Turnstile hint from Kitsune, if it exists."""
    try:
        info = tools.browser_page_info(tab_id=tab_id)
    except Exception:
        return None
    needs = info.get("needs_user") if isinstance(info, dict) else None
    if isinstance(needs, dict) and needs.get("reason") in ("human_check", "sign_in"):
        return needs
    return None


def _extract_turnstile_sitekey(tab_id: int) -> Optional[str]:
    """Extracts the Cloudflare Turnstile sitekey from the page.

    Searches the accessibility tree snapshot for iframes from
    challenges.cloudflare.com with the sitekey parameter, and also for
    div cf-turnstile elements with data-sitekey.
    """
    try:
        snap = tools.browser_snapshot(tab_id=tab_id)
    except Exception:
        return None
    tree = str(snap.get("snapshot", "")) if isinstance(snap, dict) else ""

    # 1) iframe cross_origin src=".../turnstile/...?sitekey=0x..."
    match = re.search(
        r'src="[^"]*challenges\.cloudflare\.com[^"]*sitekey=([0-9A-Za-z]+)',
        tree,
    )
    if match:
        return match.group(1)

    # 2) div cf-turnstile data-sitekey="0x..."
    match = re.search(r'data-sitekey="([0-9A-Za-z]+)"', tree)
    if match:
        return match.group(1)

    return None


def _click_turnstile_widget(tab_id: int) -> bool:
    """Clicks the Turnstile widget on the page to start verification."""
    # Tries to click the Turnstile iframe first
    for selector in [
        "iframe[src*='challenges.cloudflare.com']",
        "div.cf-turnstile",
        "[data-sitekey]",
        "iframe[src*='turnstile']",
    ]:
        try:
            res = tools.browser_click(selector=selector, tab_id=tab_id)
            if res.get("ok"):
                logger.info(f"Turnstile click performed with selector: {selector}")
                return True
        except Exception:
            continue
    return False


async def _wait_for_turnstile_token(
    tab_id: int, max_wait_seconds: int = 45
) -> Optional[str]:
    """Waits for the cf-turnstile-response token to appear on the page.

    After clicking the widget, Cloudflare fills a hidden input
    ``<input name="cf-turnstile-response" value="TOKEN">`` and, in Akirabox,
    enables the download button. Polls the snapshot and page links.
    When the download button is enabled, clicks it to get the
    direct /download/ link.
    """
    deadline = asyncio.get_event_loop().time() + max_wait_seconds
    turnstile_resolved = False
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(2.0)

        # 1) Checks if the direct download link has already appeared.
        for link in _page_links(tab_id):
            href = (link.get("href") or "").strip()
            if not href or href.startswith("#"):
                continue
            if re.search(r"akirabox\.(?:com|to)/download/", href):
                return href

        # 2) Checks the page text for the direct download link.
        text = _page_text(tab_id)
        match = re.search(
            r"https?://(?:download\.)?akirabox\.(?:com|to)/download/[^\s\"'<>]+",
            text,
        )
        if match:
            return match.group(0)

        # 3) Turnstile resolved: "Tick the box above first" is gone.
        #    Now clicks the download button to release the /download/ link.
        if not turnstile_resolved and "Tick the box above first" not in text:
            turnstile_resolved = True
            logger.info("Turnstile resolved; clicking the download button.")
            # Tries to click the download button
            for selector in [
                "button:has-text('Download')",
                "a:has-text('Download')",
                "button[class*='download']",
                "a[class*='download']",
            ]:
                try:
                    res = tools.browser_click(selector=selector, tab_id=tab_id)
                    if res.get("ok"):
                        logger.info(f"Download click performed: {selector}")
                        break
                except Exception:
                    continue
            await asyncio.sleep(3.0)
            continue

        # 4) After clicking download, the /download/ link should appear.
        if turnstile_resolved:
            for link in _page_links(tab_id):
                href = (link.get("href") or "").strip()
                if not href or href.startswith("#"):
                    continue
                if re.search(r"akirabox\.(?:com|to)/download/", href):
                    return href
            text = _page_text(tab_id)
            match = re.search(
                r"https?://(?:download\.)?akirabox\.(?:com|to)/download/[^\s\"'<>]+",
                text,
            )
            if match:
                return match.group(0)

    return None


def _extract_akirabox_cookies(tab_id: int) -> dict:
    """Extracts all session cookies from the browser for the akirabox domain.

    After resolving Turnstile, the browser has session cookies (including
    Cloudflare challenge cookies and Akirabox session cookies) that are necessary
    to download the direct link with aria2c/curl.
    """
    cookies: dict = {}
    try:
        # Gets all cookies from the browser (no domain filter)
        res = tools.browser_cookies(op="get")
    except Exception as exc:
        logger.debug(f"Could not get cookies: {exc}")
        return cookies

    if not res.get("ok", True):
        logger.debug(f"browser_cookies failed: {res}")
        return cookies

    for cookie in res.get("cookies", []) or []:
        if not isinstance(cookie, dict):
            continue
        domain = (cookie.get("domain") or "").lower()
        name = cookie.get("name") or ""
        value = cookie.get("value") or ""
        if not name or not value:
            continue
        # Accepts cookies from any domain related to akirabox/cloudflare
        # or without a specific domain (session cookies from the current page)
        if "akirabox" in domain or "cloudflare" in domain or not domain:
            cookies[name] = value

    return cookies


async def _fetch_html(url: str, timeout: float = 30.0) -> str:
    """Fetches the HTML of a page using a direct HTTP request (httpx)."""
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


def _extract_links_from_html(html: str, base_url: str) -> list[dict]:
    """Extracts all <a href> links from HTML with visible text."""
    soup = BeautifulSoup(html, "html.parser")
    links: list[dict] = []
    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()
        text = a.get_text(" ", strip=True)
        if href:
            absolute = urljoin(base_url, href)
            links.append({"href": absolute, "text": text})
    return links


def _has_turnstile(html: str) -> bool:
    """Indicates whether the HTML contains the Cloudflare Turnstile widget."""
    return bool(re.search(r"challenges\.cloudflare\.com|cf-turnstile|data-sitekey", html, re.I))


def _extract_cookies_from_client(client: httpx.AsyncClient, host_hint: str = "") -> dict:
    """Extracts relevant cookies from the httpx client for a domain."""
    cookies: dict = {}
    try:
        jar = client.cookies
        for cookie in jar:
            name = cookie.name or ""
            value = cookie.value or ""
            domain = (cookie.domain or "").lower()
            if not name or not value:
                continue
            if not host_hint or host_hint in domain or "cloudflare" in domain or not domain:
                cookies[name] = value
    except Exception as exc:
        logger.debug(f"Could not extract cookies: {exc}")
    return cookies


_AKIRABOX_DOWNLOAD_RE = re.compile(
    r"https?://(?:[\w-]+\.)?akirabox\.(?:com|to)/download/[^\s\"'<>]+"
)


def _find_direct_download_url(html: str, base_url: str) -> Optional[str]:
    """Looks for the Akirabox direct /download/ link in anchors or in the HTML text."""
    for link in _extract_links_from_html(html, base_url):
        href = link.get("href", "")
        if _AKIRABOX_DOWNLOAD_RE.match(href):
            return href
    match = _AKIRABOX_DOWNLOAD_RE.search(html)
    return html_lib.unescape(match.group(0)) if match else None


async def _get_page(url: str) -> tuple[str, dict]:
    """Downloads the page via HTTP and returns the HTML with Akirabox session cookies."""
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=30.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text, _extract_cookies_from_client(client, "akirabox")


async def _resolve_akirabox_in_browser(url: str) -> ResolvedDownload:
    """Passes Turnstile on a real Chrome (patchright) and reads the /download/ link from the page."""
    logger.info(f"/download/ link did not come in HTML; resolving in browser: {url}")
    try:
        resolution = await turnstile_solver.resolve_link(url)
    except TurnstileSolverError as exc:
        raise ResolverHumanCheckError(
            f"Could not pass the Akirabox verification (Cloudflare Turnstile): {exc}"
        ) from exc
    logger.info(
        f"Direct link resolved in browser: {resolution.url[:80]}... "
        f"({len(resolution.cookies)} cookie(s) extracted)"
    )
    return ResolvedDownload(url=resolution.url, cookies=resolution.cookies)


def _normalize_akirabox_share_url(url: str) -> str:
    """Normalizes akirabox.com to akirabox.to (current domain) on sharing pages."""
    parsed = urlparse(url)
    if "akirabox" not in parsed.netloc.lower():
        return url
    host = "akirabox.to"
    path = parsed.path or "/"
    if "/download/" in path:
        return url
    if not path.rstrip("/").endswith(("/file", "/folder")):
        path = path.rstrip("/") + "/file"
    return f"https://{host}{path}" + (f"?{parsed.query}" if parsed.query else "")


def _akirabox_file_links(links: list[dict]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for link in links:
        href = (link.get("href") or "").strip()
        if not href:
            continue
        if not re.search(r"akirabox\.(?:com|to)/[A-Za-z0-9]+/file(?:$|[?#])", href):
            continue
        if href in seen:
            continue
        seen.add(href)
        result.append(href)
    return result


async def resolve_akirabox_folder(url: str, max_retries: int = 3) -> list[str]:
    """Expands an Akirabox folder (/folder) into the file links it contains.

    Akirabox does not have a single download link for a folder: each file
    has its own /file page. The previous version added "/file" to the folder
    URL and got 404, bringing down all DLCs.
    """
    normalized_url = _normalize_akirabox_share_url(url)
    if "/folder" not in normalized_url:
        raise RuntimeError(f"URL is not an Akirabox folder: {url}")

    last_error: Optional[Exception] = None

    # Path with Kitsune (Zen Browser open with extension).
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _resolve_akirabox_folder_kitsune(normalized_url, max_retries)
        except Exception as exc:
            last_error = exc
            logger.warning(
                f"Kitsune failed to expand Akirabox folder ({exc}). "
                f"Trying browserless method..."
            )

    # Caminho sem Kitsune (HTTP direto).
    try:
        return await _resolve_akirabox_folder_direct(normalized_url, max_retries)
    except ResolverHumanCheckError:
        raise
    except Exception as exc:
        if last_error:
            raise RuntimeError(
                f"Failed to expand Akirabox folder (Kitsune: {last_error}; direct: {exc})"
            ) from exc
        raise


async def _resolve_akirabox_folder_kitsune(
    normalized_url: str, max_retries: int
) -> list[str]:
    """Expands Akirabox folder using Kitsune (Zen Browser)."""
    _ensure_kitsune()
    logger.info(f"Expanding Akirabox folder in Zen Browser via Kitsune: {normalized_url}")
    tab_id = None
    try:
        tab_res = tools.browser_tabs(action="new", url=normalized_url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Failed to open tab in Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"Tab ID not returned by Kitsune: {tab_res}")

        for attempt in range(max_retries + 2):
            await asyncio.sleep(1.5)
            links = _akirabox_file_links(_page_links(tab_id))
            if links:
                logger.info(
                    f"Akirabox folder resolved: {len(links)} file(s) found."
                )
                return links

            needs_user = _needs_human_check(tab_id)
            if needs_user:
                raise ResolverHumanCheckError(
                    "Akirabox requires human verification (Cloudflare Turnstile) to list the folder."
                )

        raise RuntimeError(f"No file found in Akirabox folder: {normalized_url}")
    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Error closing tab {tab_id}: {e}")


async def _resolve_akirabox_folder_direct(
    normalized_url: str, max_retries: int
) -> list[str]:
    """Expands Akirabox folder using direct HTTP (no browser)."""
    logger.info(f"Expanding Akirabox folder via direct HTTP: {normalized_url}")

    for attempt in range(max_retries + 1):
        try:
            html, _cookies = await _get_page(normalized_url)

            shortlink = resolve_shortlink(html, normalized_url)
            if shortlink:
                logger.info(f"Encurtador resolvido: {shortlink}")
                return [shortlink]

            links = _extract_links_from_html(html, normalized_url)
            file_links = _akirabox_file_links(links)
            if file_links:
                logger.info(
                    f"Akirabox folder resolved: {len(file_links)} file(s) found."
                )
                return file_links

            if _has_turnstile(html):
                raise ResolverHumanCheckError(
                    "Akirabox requires human verification (Cloudflare Turnstile) to list the folder: "
                    f"{normalized_url}"
                )

            logger.warning(
                f"No file link found on attempt {attempt + 1}"
            )
        except ResolverHumanCheckError:
            raise
        except Exception as exc:
            logger.warning(f"Failed to expand Akirabox folder (attempt {attempt + 1}): {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2.0)

    raise RuntimeError(f"No file found in Akirabox folder: {normalized_url}")


async def resolve_akirabox_link(
    url: str,
    max_retries: int = 3,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> ResolvedDownload:
    """
    Resolves an Akirabox file link to the direct .pkg download URL.

    Tries Kitsune first (when USE_KITSUNE=true). If Kitsune raises an error
    (e.g.: browser not open), falls back to the browserless method: direct HTTP and, if the
    page only releases the link after Cloudflare Turnstile, opens a real Chrome with
    patchright to pass verification and read the link from the DOM.

    Returns the URL + session cookies for later download via aria2c/curl.
    Raises ResolverHumanCheckError if the browser cannot pass Turnstile.
    """
    normalized_url = _normalize_akirabox_share_url(url)
    if "/folder" in normalized_url:
        raise RuntimeError(
            "Akirabox folder URL must be expanded with resolve_akirabox_folder(), "
            f"not resolved as a single file: {normalized_url}"
        )

    last_error: Optional[Exception] = None

    # Path with Kitsune (Zen Browser open with extension).
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _resolve_akirabox_link_kitsune(normalized_url, max_retries)
        except Exception as exc:
            last_error = exc
            logger.warning(
                f"Kitsune falhou ao resolver link Akirabox ({exc}). "
                f"Tentando método sem navegador..."
            )

    # Caminho sem Kitsune (HTTP direto + patchright para Turnstile).
    try:
        return await _resolve_akirabox_link_direct(normalized_url, max_retries)
    except ResolverHumanCheckError:
        raise
    except Exception as exc:
        if last_error:
            raise RuntimeError(
                f"Falha ao resolver link Akirabox (Kitsune: {last_error}; direto: {exc})"
            ) from exc
        raise


async def _resolve_akirabox_link_kitsune(
    normalized_url: str, max_retries: int
) -> ResolvedDownload:
    """Resolve link Akirabox usando o Kitsune (Zen Browser)."""
    _ensure_kitsune()
    logger.info(f"Resolving Akirabox link in Zen Browser via Kitsune: {normalized_url}")
    tab_id = None

    try:
        tab_res = tools.browser_tabs(action="new", url=normalized_url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Failed to open tab in Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"Tab ID not returned by Kitsune: {tab_res}")

        direct_download_url = None
        human_check_seen = False

        for _attempt in range(max_retries + 5):
            await asyncio.sleep(1.5)

            # 1) Direct link already present in DOM (Turnstile already resolved)
            for link in _page_links(tab_id):
                href = (link.get("href") or "").strip()
                if not href or href.startswith("#"):
                    continue
                absolute = urljoin(normalized_url, href)
                if re.search(r"akirabox\.(?:com|to)/download/", absolute):
                    direct_download_url = absolute
                    break
            if direct_download_url:
                break

            # 2) Direct URL exposed as text on the page
            text = _page_text(tab_id)
            match = re.search(
                r"https?://(?:download\.)?akirabox\.(?:com|to)/download/[^\s\"'<>]+",
                text,
            )
            if match:
                direct_download_url = match.group(0)
                break

            # 3) Turnstile detectado
            needs_user = _needs_human_check(tab_id)
            if needs_user and not human_check_seen:
                human_check_seen = True
                sitekey = _extract_turnstile_sitekey(tab_id)
                if sitekey:
                    logger.info(
                        f"Turnstile detectado com sitekey {sitekey}; "
                        f"tentando resolver via clique no widget."
                    )

            # If we already identified Turnstile, try clicking the widget
            if human_check_seen and not direct_download_url:
                clicked = _click_turnstile_widget(tab_id)
                if clicked:
                    token_url = await _wait_for_turnstile_token(tab_id)
                    if token_url:
                        direct_download_url = token_url
                        break
                    await asyncio.sleep(3.0)
                    continue
                else:
                    logger.warning("Could not click the Turnstile widget.")
                    break

            if "Tick the box above first" in text and not human_check_seen:
                human_check_seen = True

        if human_check_seen and not direct_download_url:
            raise ResolverHumanCheckError(
                "Akirabox requires human verification (Cloudflare Turnstile) before releasing "
                f"the download. Resolve in Zen Browser or use another mirror: {normalized_url}"
            )

        if not direct_download_url:
            raise RuntimeError(
                f"Could not locate the Akirabox direct download link on the page: {normalized_url}"
            )

        cookies = _extract_akirabox_cookies(tab_id)
        logger.info(
            f"Link direto resolvido com sucesso: {direct_download_url[:80]}... "
            f"({len(cookies)} cookie(s) extracted)"
        )
        return ResolvedDownload(url=direct_download_url, cookies=cookies)

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Error closing tab {tab_id}: {e}")


async def _resolve_akirabox_link_direct(
    normalized_url: str, max_retries: int
) -> ResolvedDownload:
    """Resolve link Akirabox usando HTTP direto + patchright para Turnstile."""
    logger.info(f"Resolving Akirabox link via direct HTTP: {normalized_url}")

    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            html, cookies = await _get_page(normalized_url)

            shortlink = resolve_shortlink(html, normalized_url)
            if shortlink:
                logger.info(f"Encurtador resolvido: {shortlink}")
                return ResolvedDownload(url=shortlink)

            direct_download_url = _find_direct_download_url(html, normalized_url)
            if direct_download_url:
                logger.info(
                    f"Link direto resolvido com sucesso: {direct_download_url[:80]}... "
                    f"({len(cookies)} cookie(s) extracted)"
                )
                return ResolvedDownload(url=direct_download_url, cookies=cookies)

            # The Akirabox page is built by JavaScript and only releases the /download/ link
            # after Turnstile: the raw HTML never brings it. Pass to the real browser.
            return await _resolve_akirabox_in_browser(normalized_url)

        except ResolverHumanCheckError:
            raise
        except Exception as exc:
            last_error = exc
            logger.warning(f"Falha ao resolver link Akirabox (tentativa {attempt + 1}): {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2.0)

    if last_error:
        raise last_error
    raise RuntimeError(f"Could not locate the Akirabox direct download link: {normalized_url}")


async def resolve_1fichier_link(url: str, max_wait_seconds: int = 70) -> str:
    """
    Resolves a shared 1fichier link to the direct download URL.

    Tries Kitsune first (when USE_KITSUNE=true). If Kitsune raises an error,
    falls back to the 1fichier-dl engine (no browser) via ``resolve_1fichier_link_engine``.
    """
    last_error: Optional[Exception] = None

    # Path with Kitsune (Zen Browser open with extension).
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _resolve_1fichier_link_kitsune(url, max_wait_seconds)
        except Exception as exc:
            last_error = exc
            logger.warning(
                f"Kitsune falhou ao resolver link 1fichier ({exc}). "
                f"Tentando engine sem navegador..."
            )

    # Caminho sem Kitsune (engine 1fichier-dl, sem navegador).
    try:
        return await resolve_1fichier_link_engine(url)
    except Exception as exc:
        if last_error:
            raise RuntimeError(
                f"Falha ao resolver link 1fichier (Kitsune: {last_error}; engine: {exc})"
            ) from exc
        raise


async def _resolve_1fichier_link_kitsune(url: str, max_wait_seconds: int) -> str:
    """Resolve link 1fichier usando o Kitsune (Zen Browser)."""
    _ensure_kitsune()

    logger.info(f"Resolving 1fichier link in Zen Browser via Kitsune: {url}")
    tab_id = None

    try:
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Failed to open tab in Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"Tab ID not returned by Kitsune: {tab_res}")

        direct_download_url = None
        direct_host_re = re.compile(r"://(?:c-|a-|d-)[^/]*\.1fichier\.com/")

        # Aguarda o countdown de download do 1fichier (até 60 segundos)
        for _attempt in range(max(1, max_wait_seconds // 5)):
            await asyncio.sleep(5)

            # Only accepts the temporary file host (c-*/a-*.1fichier.com).
            # Any other link on the page is ads/navigation.
            for link in _page_links(tab_id):
                href = (link.get("href") or "").strip()
                if direct_host_re.search(href):
                    direct_download_url = href
                    break
            if direct_download_url:
                break

            text = _page_text(tab_id)
            match = re.search(
                r"https?://(?:c-|a-|d-)[^\s\"'<>]*\.1fichier\.com/[^\s\"'<>]+",
                text,
            )
            if match:
                direct_download_url = match.group(0)
                break

            # Checks if the countdown is over (button no longer has "disabled")
            if "Free download in" not in text and "Start download" in text:
                click_res = tools.browser_click(selector="#dlw", tab_id=tab_id)
                if click_res.get("ok"):
                    await asyncio.sleep(3)
                    for link in _page_links(tab_id):
                        href = (link.get("href") or "").strip()
                        if direct_host_re.search(href):
                            direct_download_url = href
                            break
                    if direct_download_url:
                        break

        if not direct_download_url:
            raise RuntimeError(
                f"Could not locate the 1fichier direct download link on the page: {url}"
            )

        logger.info(f"Link direto resolvido com sucesso: {mask_url(direct_download_url)}")
        return direct_download_url

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Error closing tab {tab_id}: {e}")


async def resolve_1fichier_link_engine(
    url: str,
    timeout: int = 30,
    password: Optional[str] = None,
    proxy: Optional[str] = None,
) -> str:
    """
    Resolves a shared 1fichier link to the direct download URL
    using the 1fichier-dl-cli engine, without needing a browser (Kitsune/Zen).

    Returns only the direct URL (short-validity temporary link).
    For full download (resolve + transfer in one step), use
    ``fichier_downloader.download_1fichier_file`` directly.
    """
    password = password or None
    proxy = proxy or None
    return await fichier_downloader.resolve_1fichier_direct_link(
        url=url,
        timeout=timeout,
        password=password,
        proxy=proxy,
    )


# File servers that may appear on DownloadGamePS3 aggregator pages.
_FILE_HOST_PATTERNS = (
    r"https?://(?:www\.)?akirabox\.(?:com|to)/[A-Za-z0-9]+/file",
    r"https?://(?:www\.)?1fichier\.com/\?[A-Za-z0-9]+(?:&[^\s\"'<>]*)?",
    r"https?://(?:www\.)?ranoz?\.gg/file/[A-Za-z0-9]+",
    r"https?://(?:www\.)?mediafire\.com/(?:file|file_premium|download)[^\s\"'<>]*",
    r"https?://(?:www\.)?mega\.nz/(?:file|folder)/[^\s\"'<>]+",
    r"https?://(?:www\.)?vikingfile\.com/[^\s\"'<>]+",
    r"https?://(?:www\.)?uptobox\.com/[^\s\"'<>]+",
)

# Hosts the downloader can fetch with aria2c, best first. Akirabox is the user's
# preference; 1fichier limits speed and downloads per IP. Pages of other hosts
# (Mediafire, Ranoz, ...) are not resolved to a file yet, so they go last.
_HOST_PREFERENCE = ("akirabox", "vikingfile", "1fichier")


def _order_by_host_preference(links: list[str]) -> list[str]:
    """Stable sort: preferred hosts first, the rest in page order."""

    def rank(link: str) -> int:
        lowered = link.lower()
        for position, host in enumerate(_HOST_PREFERENCE):
            if host in lowered:
                return position
        return len(_HOST_PREFERENCE)

    return sorted(links, key=rank)


def _extract_file_host_links(links: list[dict], text: str) -> list[str]:
    """Extracts file hosting links from the DOM and visible page text."""
    candidates: list[str] = []

    for link in links:
        href = (link.get("href") or "").strip()
        if href:
            candidates.append(href)
    candidates.extend(text.split())

    found: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        for pattern in _FILE_HOST_PATTERNS:
            match = re.search(pattern, candidate)
            if not match:
                continue
            url = match.group(0).rstrip(").,;\"'")
            if url in seen:
                continue
            seen.add(url)
            found.append(url)
            break
    return found


async def resolve_downloadgameps3_link(url: str, max_retries: int = 3) -> str:
    """Returns the preferred host link of a downloadgameps3.net/com page."""
    links = await resolve_downloadgameps3_links(url, max_retries=max_retries)
    return links[0]


async def resolve_downloadgameps3_links(url: str, max_retries: int = 3) -> list[str]:
    """
    Accesses a downloadgameps3.net/com page and extracts every host link it lists
    (Akirabox, VikingFile, 1fichier, ranoz.gg, mediafire, etc.), best host first.

    Hosts protect their files differently (Turnstile, shorteners), so callers try
    each link in order until one downloads. The links are still the hosts' own
    pages: each one needs its host-specific resolution.

    Tries Kitsune first (when USE_KITSUNE=true). If Kitsune raises an error,
    falls back to direct HTTP method with FastForward to resolve shorteners.
    """
    last_error: Optional[Exception] = None

    # Path with Kitsune (Zen Browser open with extension).
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return _order_by_host_preference(await _resolve_downloadgameps3_links_kitsune(url, max_retries))
        except Exception as exc:
            last_error = exc
            logger.warning(
                f"Kitsune falhou ao resolver DownloadGamePS3 ({exc}). "
                f"Tentando método HTTP direto..."
            )

    # Caminho sem Kitsune (HTTP direto + FastForward).
    try:
        return _order_by_host_preference(await _resolve_downloadgameps3_links_direct(url, max_retries))
    except Exception as exc:
        if last_error:
            raise RuntimeError(
                f"Failed to resolve DownloadGamePS3 (Kitsune: {last_error}; direct: {exc})"
            ) from exc
        raise


async def _resolve_downloadgameps3_links_kitsune(url: str, max_retries: int) -> list[str]:
    """Resolves DownloadGamePS3 page using Kitsune (Zen Browser), returning every host link."""
    _ensure_kitsune()

    logger.info(f"Resolving DownloadGamePS3 page via Kitsune: {url}")
    tab_id = None

    try:
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Failed to open tab in Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"Tab ID not returned by Kitsune: {tab_res}")

        for _attempt in range(max_retries + 2):
            await asyncio.sleep(2)
            links = _page_links(tab_id)
            text = _page_text(tab_id)
            found = _extract_file_host_links(links, text)
            if found:
                logger.info(
                    f"Download links found on DownloadGamePS3 page: {len(found)} host(s)"
                )
                return found

            needs_user = _needs_human_check(tab_id)
            if needs_user:
                raise ResolverHumanCheckError(
                    f"DownloadGamePS3 requires human verification: {url}"
                )

        raise RuntimeError(
            f"Could not find download links on page: {url}"
        )

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Error closing tab {tab_id}: {e}")


async def _resolve_downloadgameps3_links_direct(url: str, max_retries: int) -> list[str]:
    """Resolves DownloadGamePS3 page using direct HTTP + FastForward, returning every host link."""
    logger.info(f"Resolving DownloadGamePS3 page via direct HTTP: {url}")

    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            html = await _fetch_html(url, timeout=30.0)

            # Tentativa de resolver encurtador de link (FastForward logic)
            shortlink = resolve_shortlink(html, url)
            if shortlink:
                logger.info(f"Encurtador resolvido: {shortlink}")
                return [shortlink]

            links = _extract_links_from_html(html, url)
            text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
            found = _extract_file_host_links(links, text)
            if found:
                logger.info(
                    f"Download links found on DownloadGamePS3 page: {len(found)} host(s)"
                )
                return found

            last_error = RuntimeError(
                f"No hosting link found on attempt {attempt + 1}"
            )
        except Exception as exc:
            last_error = exc
            logger.warning(f"Failed to resolve DownloadGamePS3 (attempt {attempt + 1}): {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2.0)

    if last_error:
        raise last_error
    raise RuntimeError(f"Could not find download links on page: {url}")


def _is_vikingfile_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return "vikingfile" in host or "vik1ngf1le" in host


def _is_vikingfile_direct_file_url(url: str) -> bool:
    """True when the URL already points at the file (``/d/<token>/<filename>``).

    Only the intermediate ``/f/<token>`` page needs the Turnstile. Opening a direct
    file URL in the browser starts a "Save as" download instead of rendering a page.
    """
    return re.match(r"^/d/[^/]+/.+", unquote(urlparse(url).path)) is not None


async def _resolve_vikingfile_link(url: str, max_retries: int = 3) -> ResolvedDownload:
    """Resolves a VikingFile page (``/f/<token>``) into the direct file link.

    Like Akirabox, VikingFile hides the real URL behind a Cloudflare Turnstile, so the
    real browser (turnstile_solver) passes it and reads the link from the DOM together
    with the session cookies. Kitsune is not used here: opening the page in the user's
    browser makes the site start the download there, bypassing aria2c.
    """
    logger.info(f"Resolving VikingFile link via browser: {url}")
    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            resolution = await turnstile_solver.resolve_link(url, link_pattern=_VIKINGFILE_LINK_PATTERN)
        except TurnstileSolverError as exc:
            raise ResolverHumanCheckError(
                f"Could not pass the VikingFile verification (Cloudflare Turnstile): {exc}"
            ) from exc
        except Exception as exc:
            last_error = exc
            logger.warning(f"Failed to resolve VikingFile link (attempt {attempt + 1}): {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2.0)
            continue
        logger.info(
            f"VikingFile direct link resolved: {mask_url(resolution.url)} "
            f"({len(resolution.cookies)} cookie(s) extracted)"
        )
        return ResolvedDownload(url=resolution.url, cookies=resolution.cookies)
    raise last_error or RuntimeError(f"Could not resolve VikingFile download link: {url}")


async def resolve_download_urls(
    url: str,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> list[ResolvedDownload]:
    """
    Resolves a download URL into one or more direct URLs.

    Akirabox folders contain multiple files and return a list; everything else
    returns a single-element list.

    Returns ``ResolvedDownload`` objects containing the direct URL and session
    cookies (when applicable, e.g. Akirabox with resolved Turnstile). For
    Akirabox with ``target_dir`` provided, the download is done by the browser
    and the file path is in ``downloaded_path``.
    """
    url_lower = url.lower()
    if "akirabox" in url_lower:
        if "/folder" in url_lower:
            # Folders return only URLs (no cookies, since each file is resolved individually)
            links = await resolve_akirabox_folder(url)
            return [ResolvedDownload(url=link) for link in links]
        result = await resolve_akirabox_link(
            url, target_dir=target_dir, custom_filename=custom_filename
        )
        return [result]

    if "1fichier" in url_lower:
        try:
            direct = await resolve_1fichier_link_engine(url)
            return [ResolvedDownload(url=direct)]
        except Exception as exc:
            message = str(exc).lower()
            # Password is not something the browser fallback resolves; fail fast.
            if "senha" in message or "password" in message:
                raise RuntimeError(
                    f"1fichier file password-protected and the password informed on the game "
                    f"page is missing/incorrect: {exc}"
                ) from exc
            logger.warning(f"1fichier-dl engine failed ({exc}), trying Kitsune/browserless.")
        direct = await resolve_1fichier_link(url)
        return [ResolvedDownload(url=direct)]

    if "downloadgameps3" in url_lower:
        direct = await resolve_downloadgameps3_link(url)
        return [ResolvedDownload(url=direct)]

    if _is_vikingfile_url(url):
        if _is_vikingfile_direct_file_url(url):
            return [ResolvedDownload(url=url)]
        return [await _resolve_vikingfile_link(url)]

    return [ResolvedDownload(url=url)]


async def resolve_download_url(
    url: str,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> ResolvedDownload:
    """
    Compatibility: resolves a URL and returns the first direct link.

    For Akirabox folders, use ``resolve_download_urls`` to get all
    files; this function returns only the first.
    """
    resolved = await resolve_download_urls(url, target_dir=target_dir, custom_filename=custom_filename)
    if not resolved:
        raise RuntimeError(f"No download link resolved for: {url}")
    return resolved[0]
