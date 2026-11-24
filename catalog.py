import asyncio
import base64
import logging
import re
import urllib.parse

import httpx
from bs4 import BeautifulSoup

import config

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
}


def _ensure_kitsune():
    if not _KITSUNE_AVAILABLE:
        raise RuntimeError("Kitsune is not installed/available in this environment.")
    if not hasattr(tools, "client") or tools.client is None:
        tools.client = BridgeClient()


async def _fetch_html(url: str, selector: str = "body", wait_seconds: float = 1.5) -> str:
    """
    Fetches the HTML of a page.

    When ``config.USE_KITSUNE`` is true and Kitsune is available,
    tries first via the Zen Browser through Kitsune MCP. On error (e.g.:
    browser not open), falls back to direct HTTP request (httpx).
    When ``USE_KITSUNE`` is false, goes straight to direct HTTP.
    """
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _fetch_html_via_kitsune(url, selector=selector, wait_seconds=wait_seconds)
        except Exception as exc:
            logger.warning(f"Kitsune unavailable for {url} ({exc}). Using direct HTTP fallback.")
    return await _fetch_html_direct(url)


async def _fetch_html_via_kitsune(url: str, selector: str = "body", wait_seconds: float = 1.5) -> str:
    """
    Opens a tab in Zen Browser via Kitsune MCP, waits for script rendering,
    captures the outerHTML of the desired selector, and closes the tab.
    """
    _ensure_kitsune()
    tab_id = None
    logger.debug(f"Opening tab in Zen Browser via Kitsune: {url}")
    try:
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=20000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Failed to open tab in Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"Tab ID not returned by Kitsune: {tab_res}")

        # Waits for script execution (decryption and spoilers)
        await asyncio.sleep(wait_seconds)

        res = tools.browser_html(selector=selector, tab_id=tab_id)
        html = res.get("html", "")
        if not html:
            # Fallback to the full body if the specific selector fails
            res_body = tools.browser_html(selector="body", tab_id=tab_id)
            html = res_body.get("html", "")

        logger.debug(f"HTML captured from {url} ({len(html)} characters).")
        return html
    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Error closing tab {tab_id}: {e}")


async def _fetch_html_direct(url: str, timeout: float = 20.0) -> str:
    """
    Fetches the HTML of a page using a direct HTTP request (httpx),
    without relying on a browser.
    """
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


def _decode_secure_data_elements(soup: BeautifulSoup):
    """
    Fallback if HTML comes from a direct request without a browser:
    Decodes div.secure-data elements that use the data-payload attribute in base64 unicode.
    """
    for div in soup.find_all("div", class_="secure-data"):
        payload = div.get("data-payload")
        if payload:
            try:
                decoded_bytes = base64.b64decode(payload)
                decoded_text = urllib.parse.unquote("".join("%{:02x}".format(b) for b in decoded_bytes))
                div.clear()
                div.append(BeautifulSoup(decoded_text, "html.parser"))
            except Exception:
                pass


def _relevance_score(title: str, query: str) -> tuple:
    """
    Returns a sorting tuple to rank search results.
    Smaller = more relevant. Prioritizes:
    1. Shorter title (fewer extra words, e.g. 'Spider Man' before 'Spider Man Miles Morales')
    2. More query words found in the title
    3. Title starts with the query
    """
    title_lower = title.lower()
    q_lower = query.lower()
    q_words = [w for w in re.split(r"[\s\-_:/]+", q_lower) if len(w) > 2]
    words_found = sum(1 for w in q_words if w in title_lower)
    starts_with_query = 0 if title_lower.startswith(q_lower) else 1
    # Shorter title is more likely to be the original game, not a variant/spin-off
    title_len = len(title_lower)
    return (starts_with_query, -words_found, title_len)


def _query_variations(query: str) -> list[str]:
    """
    Generates search query variations to find results even when
    the user types the name differently (e.g. "Spiderman", "Spider-Man",
    "Spider man", "spiderman").
    """
    q = query.strip()
    candidates = [
        q,
        # Remove hyphens and spaces
        q.replace("-", "").replace(" ", ""),
        q.replace("-", " "),
        q.replace(" ", "-"),
        q.replace("-", " ").replace(" ", "-"),
    ]

    # Remove common articles at the beginning
    for article in ("the ", "o ", "a ", "os ", "as "):
        if q.lower().startswith(article):
            candidates.append(q[len(article):].strip())

    # Alphanumeric-only version (strips punctuation)
    candidates.append(re.sub(r"[^a-z0-9]", "", q.lower()))

    # Keeps preference order (original query first), without duplicates
    # or empty ones. Order must be stable: a set would shuffle attempts
    # on each execution.
    return list(dict.fromkeys(v for v in candidates if v))


async def search_games(query: str, limit: int = 5) -> list[dict]:
    """
    Searches for games on the site. Uses Kitsune (Zen Browser) first, when
    enabled, and falls back to direct HTTP if the browser is not available.
    Filters relevant posts by the typed term. Tries name variations
    when the original search does not return compatible results.
    """
    # Tries query variations until finding PS4-compatible results.
    for q in _query_variations(query):
        search_url = f"https://dlpsgame.com/?s={urllib.parse.quote_plus(q)}"
        logger.info(f"Searching for games: {search_url}")

        html = await _fetch_html(search_url, selector="body", wait_seconds=1.5)
        soup = BeautifulSoup(html, "html.parser")
        raw_results = []

        for heading in soup.find_all(["h1", "h2", "h3"], class_=lambda c: c and "post-title" in c):
            a = heading.find("a")
            if a and a.get("href"):
                title = a.text.strip()
                url = a["href"].strip()
                if not any(r["url"] == url for r in raw_results):
                    raw_results.append({"title": title, "url": url})

        if not raw_results:
            for article in soup.find_all("article"):
                a = article.find("a", href=True)
                if a and a.text.strip():
                    url = a["href"].strip()
                    if not any(r["url"] == url for r in raw_results):
                        raw_results.append({"title": a.text.strip(), "url": url})

        # Filters by relevance: titles that contain some significant word from the search.
        ignored_words = {"the", "and", "dos", "das", "para", "com", "game", "jogo"}
        query_words = [
            w.lower()
            for w in re.split(r"[\s\-_:/]+", q.strip())
            if len(w) > 2 and w.lower() not in ignored_words
        ]

        if not query_words:
            continue

        filtered_results = []
        for r in raw_results:
            title_lower = r["title"].lower()
            if any(w in title_lower for w in query_words):
                filtered_results.append(r)

        # Prioritizes PS4 posts, ordering by proximity to the search term
        # (shorter/exact titles win over variants like "Miles Morales").
        ps4_results = []
        generic_results = []
        other_platforms = ("ps5", "ps3", "ps2", "xbox", "switch")
        for r in filtered_results:
            platform_text = f"{r['title']} {r['url']}".lower()
            if "ps4" in platform_text:
                ps4_results.append(r)
            elif not any(platform in platform_text for platform in other_platforms):
                generic_results.append(r)

        ps4_results.sort(key=lambda r: _relevance_score(r["title"], q))
        generic_results.sort(key=lambda r: _relevance_score(r["title"], q))

        final_results = (ps4_results + generic_results)[:limit]
        if final_results:
            logger.info(
                f"Search for '{query}' (using '{q}') returned {len(raw_results)} raw posts, "
                f"{len(filtered_results)} relevant and {len(final_results)} PS4-compatible."
            )
            return final_results

        logger.info(
            f"Search for '{q}' did not return PS4-compatible results; trying next variation..."
        )

    # No variation found compatible results.
    logger.info(f"Search for '{query}' did not return PS4-compatible results in any variation.")
    return []


async def get_game_page_content(page_url: str) -> dict:
    """
    Gets the HTML content of the game page.
    Tries Kitsune first (when USE_KITSUNE=true) and, on error,
    uses direct HTTP request as fallback.
    """
    logger.info(f"Loading game page: {page_url}")

    html = await _fetch_html(page_url, selector=".post-body", wait_seconds=2.0)

    soup = BeautifulSoup(html, "html.parser")
    _decode_secure_data_elements(soup)

    title = soup.title.string.strip() if soup.title else "PS4 Game"
    h1 = soup.find("h1", class_=lambda c: c and "post-title" in c)
    if h1:
        title = h1.text.strip()

    post_body = soup.find(["div", "article"], class_=lambda c: c and any(k in c for k in ["post-body", "entry-content"]))
    content_html = str(post_body) if post_body else str(soup)
    logger.info(
        f"Page '{title}' processed: {len(content_html)} content characters "
        f"({len(html)} of raw HTML)."
    )

    return {
        "title": title,
        "url": page_url,
        "content_html": content_html,
        "raw_html": html
    }
