import re
import urllib.parse
import httpx
from bs4 import BeautifulSoup
from config import SITE_BASE_URL

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
}


async def search_games(query: str, limit: int = 5) -> list[dict]:
    """
    Pesquisa jogos no site com base no termo digitado.
    Retorna uma lista de dicts: [{'title': str, 'url': str}, ...]
    """
    search_url = f"{SITE_BASE_URL}/?s={urllib.parse.quote_plus(query)}"
    
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        resp = await client.get(search_url)
        resp.raise_for_status()
        html = resp.text

    soup = BeautifulSoup(html, "html.parser")
    results = []

    # Procura títulos de posts comuns no WordPress / dlpsgame
    for heading in soup.find_all(["h1", "h2", "h3"], class_=lambda c: c and "post-title" in c):
        a = heading.find("a")
        if a and a.get("href"):
            title = a.text.strip()
            url = a["href"].strip()
            # Evita duplicatas
            if not any(r["url"] == url for r in results):
                results.append({"title": title, "url": url})
                if len(results) >= limit:
                    break

    # Fallback se não encontrar pela classe post-title
    if not results:
        for article in soup.find_all("article"):
            a = article.find("a", href=True)
            if a and a.text.strip():
                url = a["href"].strip()
                if not any(r["url"] == url for r in results):
                    results.append({"title": a.text.strip(), "url": url})
                    if len(results) >= limit:
                        break

    return results


async def get_game_page_content(page_url: str) -> dict:
    """
    Obtém o conteúdo HTML da página do jogo.
    Retorna {'title': str, 'url': str, 'content_html': str, 'raw_html': str}
    """
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        resp = await client.get(page_url)
        resp.raise_for_status()
        html = resp.text

    soup = BeautifulSoup(html, "html.parser")
    
    title = soup.title.string.strip() if soup.title else "Jogo PS4"
    h1 = soup.find("h1", class_=lambda c: c and "post-title" in c)
    if h1:
        title = h1.text.strip()

    # Extrai o corpo principal da postagem para otimizar o envio para a LLM
    post_body = soup.find(["div", "article"], class_=lambda c: c and any(k in c for k in ["post-body", "entry-content"]))
    content_html = str(post_body) if post_body else html

    return {
        "title": title,
        "url": page_url,
        "content_html": content_html,
        "raw_html": html
    }
