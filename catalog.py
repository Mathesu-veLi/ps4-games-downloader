import asyncio
import base64
import logging
import re
import urllib.parse

import httpx
from bs4 import BeautifulSoup

import config

# O Kitsune só é importado quando realmente vai ser usado, para o bot funcionar
# mesmo sem o pacote/navegador Kitsune instalado.
try:
    from kitsune import tools  # type: ignore
    from kitsune.bridge_client import BridgeClient  # type: ignore
    _KITSUNE_AVAILABLE = True
except Exception:  # pragma: no cover - kitsune pode não estar instalado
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
        raise RuntimeError("Kitsune não está instalado/disponível neste ambiente.")
    if not hasattr(tools, "client") or tools.client is None:
        tools.client = BridgeClient()


async def _fetch_html(url: str, selector: str = "body", wait_seconds: float = 1.5) -> str:
    """
    Busca o HTML de uma página.

    Quando ``config.USE_KITSUNE`` é verdadeiro e o Kitsune está disponível,
    tenta primeiro pelo navegador Zen via Kitsune MCP. Em caso de erro (ex.:
    navegador não aberto), faz fallback para requisição HTTP direta (httpx).
    Quando ``USE_KITSUNE`` é falso, vai direto para o HTTP direto.
    """
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _fetch_html_via_kitsune(url, selector=selector, wait_seconds=wait_seconds)
        except Exception as exc:
            logger.warning(f"Kitsune indisponível para {url} ({exc}). Usando fallback HTTP direto.")
    return await _fetch_html_direct(url)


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


async def _fetch_html_direct(url: str, timeout: float = 20.0) -> str:
    """
    Busca o HTML de uma pagina usando requisicao HTTP direta (httpx),
    sem depender de navegador.
    """
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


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


def _relevance_score(title: str, query: str) -> tuple:
    """
    Retorna uma tupla de ordenação para ranquear resultados de busca.
    Menor = mais relevante. Prioriza:
    1. Título mais curto (menos palavras extras, ex: 'Spider Man' antes de 'Spider Man Miles Morales')
    2. Mais palavras da query encontradas no título
    3. Título começa com a query
    """
    title_lower = title.lower()
    q_lower = query.lower()
    q_words = [w for w in re.split(r"[\s\-_:/]+", q_lower) if len(w) > 2]
    words_found = sum(1 for w in q_words if w in title_lower)
    starts_with_query = 0 if title_lower.startswith(q_lower) else 1
    # Título mais curto é mais provável de ser o jogo original, não uma variante/spin-off
    title_len = len(title_lower)
    return (starts_with_query, -words_found, title_len)


def _query_variations(query: str) -> list[str]:
    """
    Gera variações da consulta de busca para encontrar resultados mesmo quando
    o usuário digita o nome de forma diferente (ex: "Spiderman", "Spider-Man",
    "Spider man", "spiderman").
    """
    q = query.strip()
    candidates = [
        q,
        # Remove hífens e espaços
        q.replace("-", "").replace(" ", ""),
        q.replace("-", " "),
        q.replace(" ", "-"),
        q.replace("-", " ").replace(" ", "-"),
    ]

    # Remove artigos comuns no início
    for article in ("the ", "o ", "a ", "os ", "as "):
        if q.lower().startswith(article):
            candidates.append(q[len(article):].strip())

    # Versão apenas alfanumérica (tira pontuação)
    candidates.append(re.sub(r"[^a-z0-9]", "", q.lower()))

    # Mantém a ordem de preferência (a consulta original primeiro), sem repetidas
    # nem vazias. A ordem precisa ser estável: um set embaralhava as tentativas
    # a cada execução.
    return list(dict.fromkeys(v for v in candidates if v))


async def search_games(query: str, limit: int = 5) -> list[dict]:
    """
    Pesquisa jogos no site. Usa o Kitsune (Zen Browser) primeiro, quando
    habilitado, e cai em HTTP direto se o navegador não estiver disponível.
    Filtra posts relevantes pelo termo digitado. Tenta variações do nome
    quando a busca original não retorna resultados compatíveis.
    """
    # Tenta variações da consulta até encontrar resultados compatíveis com PS4.
    for q in _query_variations(query):
        search_url = f"https://dlpsgame.com/?s={urllib.parse.quote_plus(q)}"
        logger.info(f"Buscando jogos: {search_url}")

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

        # Filtra por relevância: títulos que contenham alguma palavra significativa da busca.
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

        # Prioriza posts PS4, ordenando por proximidade ao termo de busca
        # (títulos mais curtos / exatos vencem sobre variantes como "Miles Morales").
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
                f"Busca por '{query}' (usando '{q}') retornou {len(raw_results)} posts brutos, "
                f"{len(filtered_results)} relevantes e {len(final_results)} compatíveis com PS4."
            )
            return final_results

        logger.info(
            f"Busca por '{q}' não retornou resultados compatíveis com PS4; tentando próxima variação..."
        )

    # Nenhuma variação encontrou resultados compatíveis.
    logger.info(f"Busca por '{query}' não retornou resultados compatíveis com PS4 em nenhuma variação.")
    return []


async def get_game_page_content(page_url: str) -> dict:
    """
    Obtém o conteúdo HTML da página do jogo.
    Tenta primeiro pelo Kitsune (quando USE_KITSUNE=true) e, em caso de erro,
    usa requisição HTTP direta como fallback.
    """
    logger.info(f"Carregando página do jogo: {page_url}")

    html = await _fetch_html(page_url, selector=".post-body", wait_seconds=2.0)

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
