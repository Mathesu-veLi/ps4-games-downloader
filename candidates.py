"""Compactação e formatação das postagens candidatas enviadas à LLM e ao log."""
from typing import List

from bs4 import BeautifulSoup, NavigableString

# Elementos que nunca aportam dados úteis para a escolha da versão do jogo.
_DROP_TAGS = (
    "script", "style", "noscript", "iframe", "svg", "button", "ins", "figure",
    "form", "input", "select", "textarea",
)
# Classes/IDs que indicam blocos de comentário, rede social, sidebar, pub, navegação.
_DROP_CLASS_HINTS = (
    "wpdiscuz", "comment", "comments", "reply", "share", "social", "sidebar",
    "advert", "adsbygoogle", "breadcrumb", "author-box", "post-navigation",
    "related", "popular", "newsletter", "widget", "menu", "nav", "header",
    "footer", "search", "tag", "category",
)
# Domínios de download que valem a pena manter como links explícitos.
_DOWNLOAD_DOMAINS = (
    "akirabox.com", "akirabox.to", "1fichier.com", "vikingfile.com",
    "downloadgameps3.net", "mediafire.com", "mega.nz", "uptobox.com",
)


def compact_html_for_llm(html: str, max_chars: int = 12000) -> str:
    """
    Reduz o HTML da página do jogo ao essencial para a LLM escolher a versão:
    - Remove scripts, estilos, iframes, botões, formulários, figuras.
    - Remove blocos de comentário, redes sociais, sidebar, publicidade, navegação.
    - Converte links de download conhecidos em "label <url>"; remove o restante.
    - Extrai apenas texto visível (títulos, parágrafos, itens de lista, tabelas).
    - Trunca para max_chars, preservando as informações mais relevantes.
    """
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()

    for tag in soup.find_all(
        attrs={
            "class": lambda c: c
            and any(h in " ".join(c).lower() for h in _DROP_CLASS_HINTS)
        }
    ):
        tag.decompose()
    for tag in soup.find_all(
        id=lambda i: i and any(h in i.lower() for h in _DROP_CLASS_HINTS)
    ):
        tag.decompose()

    # Simplifica links: mantém apenas domínios de download, com URL explícita.
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = " ".join(a.get_text(" ", strip=True).split())
        is_download = href.startswith("http") and any(
            d in href for d in _DOWNLOAD_DOMAINS
        )
        if is_download and label:
            a.replace_with(NavigableString(f"{label} <{href}>"))
        elif is_download and not label:
            a.replace_with(NavigableString(f"<{href}>"))
        else:
            a.replace_with(NavigableString(label))

    parts: List[str] = []
    seen: set[str] = set()
    for el in soup.find_all(["h1", "h2", "h3", "h4", "p", "li", "td", "th"]):
        text = " ".join(el.get_text(" ", strip=True).split())
        if not text or text in seen:
            continue
        seen.add(text)
        parts.append(text)

    body = "\n".join(parts)
    if len(body) > max_chars:
        body = body[:max_chars] + "\n[...conteúdo truncado...]"

    return body.strip()
