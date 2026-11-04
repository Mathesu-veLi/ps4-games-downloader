import asyncio
import re
import urllib.parse
import logging
import base64
from bs4 import BeautifulSoup
from kitsune import tools
from kitsune.bridge_client import BridgeClient
import httpx
from config import SITE_BASE_URL

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
}


def _ensure_kitsune():
    if not hasattr(tools, "client") or tools.client is None:
        tools.client = BridgeClient()


async def _fetch_html_via_kitsune(url: str, selector: str = "body", wait_seconds: float = 1.5) -> str:
    """
    Abre uma aba no Zen Browser através do Kitsune MCP, aguarda a renderização dos scripts,
    captura o outerHTML do seletor desejado e fecha a aba.
    """
    _ensure_kitsune()
    tab_id = None
    logger.debug(f"Abrindo aba no Zen Browser via Kitsune: {url}")
    try:
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=20000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        # Aguarda a execução dos scripts (desencriptação e spoilers)
        await asyncio.sleep(wait_seconds)

        res = tools.browser_html(selector=selector, tab_id=tab_id)
        html = res.get("html", "")
        if not html:
            # Fallback para o body inteiro caso o seletor específico falhe
            res_body = tools.browser_html(selector="body", tab_id=tab_id)
            html = res_body.get("html", "")

        logger.debug(f"HTML capturado de {url} ({len(html)} caracteres).")
        return html
    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Erro ao fechar aba {tab_id}: {e}")


def _decode_secure_data_elements(soup: BeautifulSoup):
    """
    Fallback caso o HTML venha de requisição direta sem browser:
    Decodifica elementos div.secure-data que usam o atributo data-payload em base64 unicode.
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


async def search_games(query: str, limit: int = 5) -> list[dict]:
    """
    Pesquisa jogos no site SEMPRE usando o Zen Browser via Kitsune MCP.
    Filtra posts relevantes pelo termo digitado.
    """
    search_url = f"{SITE_BASE_URL}/?s={urllib.parse.quote_plus(query)}"
    logger.info(f"Buscando jogos via Zen Browser (Kitsune): {search_url}")

    html = ""
    try:
        html = await _fetch_html_via_kitsune(search_url, selector="body", wait_seconds=1.5)
    except Exception as e:
        logger.warning(f"Kitsune indisponível para busca ({e}). Usando fallback httpx.")
        async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(search_url)
            html = resp.text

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

    # Filtra por relevância: títulos que contenham palavras da busca
    query_words = [w.lower() for w in re.split(r"\s+", query.strip()) if len(w) > 2]
    filtered_results = []
    for r in raw_results:
        title_lower = r["title"].lower()
        if any(w in title_lower for w in query_words) or not query_words:
            filtered_results.append(r)
        if len(filtered_results) >= limit:
            break

    final_results = filtered_results if filtered_results else raw_results[:limit]
    logger.info(
        f"Busca por '{query}' retornou {len(raw_results)} posts brutos e "
        f"{len(final_results)} candidatos após filtro de relevância."
    )
    return final_results


async def get_game_page_content(page_url: str) -> dict:
    """
    Obtém o conteúdo HTML da página do jogo SEMPRE a partir do Kitsune (Zen Browser),
    garantindo que todos os scripts, descriptografias de links e extensões rodem.
    """
    logger.info(f"Carregando página do jogo via Zen Browser (Kitsune): {page_url}")

    html = ""
    try:
        html = await _fetch_html_via_kitsune(page_url, selector=".post-body", wait_seconds=2.0)
    except Exception as e:
        logger.warning(f"Kitsune indisponível para carregar post ({e}). Usando fallback httpx.")
        async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(page_url)
            html = resp.text

    soup = BeautifulSoup(html, "html.parser")
    _decode_secure_data_elements(soup)

    title = soup.title.string.strip() if soup.title else "Jogo PS4"
    h1 = soup.find("h1", class_=lambda c: c and "post-title" in c)
    if h1:
        title = h1.text.strip()

    post_body = soup.find(["div", "article"], class_=lambda c: c and any(k in c for k in ["post-body", "entry-content"]))
    content_html = str(post_body) if post_body else str(soup)
    logger.info(
        f"Página '{title}' processada: {len(content_html)} caracteres de conteúdo "
        f"({len(html)} de HTML bruto)."
    )

    return {
        "title": title,
        "url": page_url,
        "content_html": content_html,
        "raw_html": html
    }
