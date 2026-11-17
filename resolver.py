import asyncio
import re
import logging
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin, urlparse
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
import html as html_lib

import config
import fichier_downloader
from downloader import mask_url
from turnstile_solver import turnstile_solver, TurnstileSolverError
from fastforward import resolve_shortlink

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
    "Accept-Language": "en-US,en;q=0.9",
}


class ResolverHumanCheckError(RuntimeError):
    """A página exige uma verificação humana (CAPTCHA/Turnstile) que não pode ser automatizada."""


@dataclass
class ResolvedDownload:
    """Resultado de uma resolução de download.

    Para links do Akirabox com Turnstile resolvido, o download é feito
    diretamente pelo navegador (Kitsune/Zen) e o caminho do arquivo fica
    em ``downloaded_path``. Para outros links, apenas ``url`` é preenchido.
    """
    url: str
    cookies: dict = field(default_factory=dict)
    downloaded_path: Optional[Path] = None


def _ensure_kitsune():
    if not _KITSUNE_AVAILABLE:
        raise RuntimeError("Kitsune não está instalado/disponível neste ambiente.")
    if not hasattr(tools, "client") or tools.client is None:
        tools.client = BridgeClient()


def _page_links(tab_id: int) -> list[dict]:
    """Links reais do DOM (href + texto). Não usa snapshot, que é truncado em 12k."""
    try:
        res = tools.browser_links(tab_id=tab_id)
    except Exception as exc:
        logger.debug(f"Falha ao ler links da aba {tab_id}: {exc}")
        return []
    if not res.get("ok", True):
        logger.debug(f"browser_links falhou: {res}")
        return []
    return [link for link in (res.get("links") or []) if isinstance(link, dict)]


def _page_text(tab_id: int) -> str:
    try:
        res = tools.browser_page_text(tab_id=tab_id)
    except Exception as exc:
        logger.debug(f"Falha ao ler texto da aba {tab_id}: {exc}")
        return ""
    return res.get("text", "") or ""


def _needs_human_check(tab_id: int) -> Optional[dict]:
    """Retorna o hint de CAPTCHA/Turnstile do Kitsune, quando existir."""
    try:
        info = tools.browser_page_info(tab_id=tab_id)
    except Exception:
        return None
    needs = info.get("needs_user") if isinstance(info, dict) else None
    if isinstance(needs, dict) and needs.get("reason") in ("human_check", "sign_in"):
        return needs
    return None


def _extract_turnstile_sitekey(tab_id: int) -> Optional[str]:
    """Extrai o sitekey do Cloudflare Turnstile da página.

    Procura no snapshot da árvore de acessibilidade por iframes do
    challenges.cloudflare.com com parâmetro sitekey, e também em
    elementos div cf-turnstile com data-sitekey.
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
    """Clica no widget Turnstile da página para iniciar a verificação."""
    # Tenta clicar no iframe do Turnstile primeiro
    for selector in [
        "iframe[src*='challenges.cloudflare.com']",
        "div.cf-turnstile",
        "[data-sitekey]",
        "iframe[src*='turnstile']",
    ]:
        try:
            res = tools.browser_click(selector=selector, tab_id=tab_id)
            if res.get("ok"):
                logger.info(f"Clique no Turnstile efetuado com seletor: {selector}")
                return True
        except Exception:
            continue
    return False


async def _wait_for_turnstile_token(
    tab_id: int, max_wait_seconds: int = 45
) -> Optional[str]:
    """Aguarda o token cf-turnstile-response aparecer na página.

    Após o clique no widget, o Cloudflare preenche um input hidden
    ``<input name="cf-turnstile-response" value="TOKEN">`` e, no Akirabox,
    habilita o botão de download. Polls o snapshot e os links da página.
    Quando o botão de download fica habilitado, clica nele para obter o
    link direto /download/.
    """
    deadline = asyncio.get_event_loop().time() + max_wait_seconds
    turnstile_resolved = False
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(2.0)

        # 1) Verifica se o link direto de download já apareceu.
        for link in _page_links(tab_id):
            href = (link.get("href") or "").strip()
            if not href or href.startswith("#"):
                continue
            if re.search(r"akirabox\.(?:com|to)/download/", href):
                return href

        # 2) Verifica o texto da página por link direto de download.
        text = _page_text(tab_id)
        match = re.search(
            r"https?://(?:download\.)?akirabox\.(?:com|to)/download/[^\s\"'<>]+",
            text,
        )
        if match:
            return match.group(0)

        # 3) Turnstile resolvido: "Tick the box above first" sumiu.
        #    Agora clica no botão de download para liberar o link /download/.
        if not turnstile_resolved and "Tick the box above first" not in text:
            turnstile_resolved = True
            logger.info("Turnstile resolvido; clicando no botão de download.")
            # Tenta clicar no botão de download
            for selector in [
                "button:has-text('Download')",
                "a:has-text('Download')",
                "button[class*='download']",
                "a[class*='download']",
            ]:
                try:
                    res = tools.browser_click(selector=selector, tab_id=tab_id)
                    if res.get("ok"):
                        logger.info(f"Clique no download efetuado: {selector}")
                        break
                except Exception:
                    continue
            await asyncio.sleep(3.0)
            continue

        # 4) Após clicar no download, o link /download/ deve aparecer.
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
    """Extrai todos os cookies de sessão do navegador para o domínio akirabox.

    Após resolver o Turnstile, o navegador tem cookies de sessão (incluindo
    cookies de desafio Cloudflare e sessão do Akirabox) que são necessários
    para baixar o link direto com aria2c/curl.
    """
    cookies: dict = {}
    try:
        # Obtém todos os cookies do navegador (sem filtro de domínio)
        res = tools.browser_cookies(op="get")
    except Exception as exc:
        logger.debug(f"Não foi possível obter cookies: {exc}")
        return cookies

    if not res.get("ok", True):
        logger.debug(f"browser_cookies falhou: {res}")
        return cookies

    for cookie in res.get("cookies", []) or []:
        if not isinstance(cookie, dict):
            continue
        domain = (cookie.get("domain") or "").lower()
        name = cookie.get("name") or ""
        value = cookie.get("value") or ""
        if not name or not value:
            continue
        # Aceita cookies de qualquer domínio relacionado ao akirabox/cloudflare
        # ou sem domínio específico (cookies de sessão da página atual)
        if "akirabox" in domain or "cloudflare" in domain or not domain:
            cookies[name] = value

    return cookies


async def _fetch_html(url: str, timeout: float = 30.0) -> str:
    """Busca o HTML de uma página usando requisição HTTP direta (httpx)."""
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


def _extract_links_from_html(html: str, base_url: str) -> list[dict]:
    """Extrai todos os links <a href> do HTML com texto visível."""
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
    """Indica se o HTML traz o widget do Cloudflare Turnstile."""
    return bool(re.search(r"challenges\.cloudflare\.com|cf-turnstile|data-sitekey", html, re.I))


def _extract_cookies_from_client(client: httpx.AsyncClient, host_hint: str = "") -> dict:
    """Extrai cookies relevantes do cliente httpx para um domínio."""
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
        logger.debug(f"Não foi possível extrair cookies: {exc}")
    return cookies


_AKIRABOX_DOWNLOAD_RE = re.compile(
    r"https?://(?:[\w-]+\.)?akirabox\.(?:com|to)/download/[^\s\"'<>]+"
)


def _find_direct_download_url(html: str, base_url: str) -> Optional[str]:
    """Procura o link direto /download/ do Akirabox nas âncoras ou no texto do HTML."""
    for link in _extract_links_from_html(html, base_url):
        href = link.get("href", "")
        if _AKIRABOX_DOWNLOAD_RE.match(href):
            return href
    match = _AKIRABOX_DOWNLOAD_RE.search(html)
    return html_lib.unescape(match.group(0)) if match else None


async def _get_page(url: str) -> tuple[str, dict]:
    """Baixa a página por HTTP e devolve o HTML com os cookies de sessão do Akirabox."""
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=30.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text, _extract_cookies_from_client(client, "akirabox")


async def _resolve_akirabox_in_browser(url: str) -> ResolvedDownload:
    """Passa o Turnstile num Chrome real (patchright) e lê o link /download/ da página."""
    logger.info(f"Link /download/ não veio no HTML; resolvendo no navegador: {url}")
    try:
        resolution = await turnstile_solver.resolve_link(url)
    except TurnstileSolverError as exc:
        raise ResolverHumanCheckError(
            f"Não consegui passar a verificação do Akirabox (Cloudflare Turnstile): {exc}"
        ) from exc
    logger.info(
        f"Link direto resolvido no navegador: {resolution.url[:80]}... "
        f"({len(resolution.cookies)} cookie(s) extraído(s))"
    )
    return ResolvedDownload(url=resolution.url, cookies=resolution.cookies)


def _normalize_akirabox_share_url(url: str) -> str:
    """Normaliza akirabox.com para akirabox.to (domínio atual) em páginas de compartilhamento."""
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
    """Expande uma pasta do Akirabox (/folder) nos links de arquivo que ela contém.

    O Akirabox não tem um link único de download para uma pasta: cada arquivo
    tem sua própria página /file. A versão anterior adicionava "/file" à URL da
    pasta e recebia 404, derrubando todos os DLCs.
    """
    normalized_url = _normalize_akirabox_share_url(url)
    if "/folder" not in normalized_url:
        raise RuntimeError(f"URL não é uma pasta do Akirabox: {url}")

    last_error: Optional[Exception] = None

    # Caminho com Kitsune (navegador Zen aberto com extensão).
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _resolve_akirabox_folder_kitsune(normalized_url, max_retries)
        except Exception as exc:
            last_error = exc
            logger.warning(
                f"Kitsune falhou ao expandir pasta Akirabox ({exc}). "
                f"Tentando método sem navegador..."
            )

    # Caminho sem Kitsune (HTTP direto).
    try:
        return await _resolve_akirabox_folder_direct(normalized_url, max_retries)
    except ResolverHumanCheckError:
        raise
    except Exception as exc:
        if last_error:
            raise RuntimeError(
                f"Falha ao expandir pasta Akirabox (Kitsune: {last_error}; direto: {exc})"
            ) from exc
        raise


async def _resolve_akirabox_folder_kitsune(
    normalized_url: str, max_retries: int
) -> list[str]:
    """Expande pasta Akirabox usando o Kitsune (Zen Browser)."""
    _ensure_kitsune()
    logger.info(f"Expandindo pasta Akirabox no Zen Browser via Kitsune: {normalized_url}")
    tab_id = None
    try:
        tab_res = tools.browser_tabs(action="new", url=normalized_url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        for attempt in range(max_retries + 2):
            await asyncio.sleep(1.5)
            links = _akirabox_file_links(_page_links(tab_id))
            if links:
                logger.info(
                    f"Pasta Akirabox resolvida: {len(links)} arquivo(s) encontrado(s)."
                )
                return links

            needs_user = _needs_human_check(tab_id)
            if needs_user:
                raise ResolverHumanCheckError(
                    "Akirabox exige verificação humana (Cloudflare Turnstile) para listar a pasta."
                )

        raise RuntimeError(f"Nenhum arquivo encontrado na pasta Akirabox: {normalized_url}")
    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Erro ao fechar aba {tab_id}: {e}")


async def _resolve_akirabox_folder_direct(
    normalized_url: str, max_retries: int
) -> list[str]:
    """Expande pasta Akirabox usando HTTP direto (sem navegador)."""
    logger.info(f"Expandindo pasta Akirabox via HTTP direto: {normalized_url}")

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
                    f"Pasta Akirabox resolvida: {len(file_links)} arquivo(s) encontrado(s)."
                )
                return file_links

            if _has_turnstile(html):
                raise ResolverHumanCheckError(
                    "Akirabox exige verificação humana (Cloudflare Turnstile) para listar a pasta: "
                    f"{normalized_url}"
                )

            logger.warning(
                f"Nenhum link de arquivo encontrado na tentativa {attempt + 1}"
            )
        except ResolverHumanCheckError:
            raise
        except Exception as exc:
            logger.warning(f"Falha ao expandir pasta Akirabox (tentativa {attempt + 1}): {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2.0)

    raise RuntimeError(f"Nenhum arquivo encontrado na pasta Akirabox: {normalized_url}")


async def resolve_akirabox_link(
    url: str,
    max_retries: int = 3,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> ResolvedDownload:
    """
    Resolve um link de arquivo do Akirabox para a URL direta de download do .pkg.

    Tenta primeiro pelo Kitsune (quando USE_KITSUNE=true). Se o Kitsune lançar erro
    (ex.: navegador não aberto), cai no método sem navegador: HTTP direto e, se a
    página só liberar o link depois do Cloudflare Turnstile, abre um Chrome real com
    o patchright para passar a verificação e ler o link do DOM.

    Devolve a URL + cookies de sessão para o download posterior via aria2c/curl.
    Levanta ResolverHumanCheckError se o navegador não conseguir passar o Turnstile.
    """
    normalized_url = _normalize_akirabox_share_url(url)
    if "/folder" in normalized_url:
        raise RuntimeError(
            "URL de pasta Akirabox deve ser expandida com resolve_akirabox_folder(), "
            f"não resolvida como arquivo único: {normalized_url}"
        )

    last_error: Optional[Exception] = None

    # Caminho com Kitsune (navegador Zen aberto com extensão).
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
    logger.info(f"Resolvendo link Akirabox no Zen Browser via Kitsune: {normalized_url}")
    tab_id = None

    try:
        tab_res = tools.browser_tabs(action="new", url=normalized_url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        direct_download_url = None
        human_check_seen = False

        for _attempt in range(max_retries + 5):
            await asyncio.sleep(1.5)

            # 1) Link direto já presente no DOM (Turnstile já resolvido)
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

            # 2) URL direta exposta como texto na página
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

            # Se já identificamos o Turnstile, tenta clicar no widget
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
                    logger.warning("Não foi possível clicar no widget Turnstile.")
                    break

            if "Tick the box above first" in text and not human_check_seen:
                human_check_seen = True

        if human_check_seen and not direct_download_url:
            raise ResolverHumanCheckError(
                "Akirabox exige verificação humana (Cloudflare Turnstile) antes de liberar "
                f"o download. Resolva no Zen Browser ou use outro espelho: {normalized_url}"
            )

        if not direct_download_url:
            raise RuntimeError(
                f"Não foi possível localizar o link direto de download do Akirabox na página: {normalized_url}"
            )

        cookies = _extract_akirabox_cookies(tab_id)
        logger.info(
            f"Link direto resolvido com sucesso: {direct_download_url[:80]}... "
            f"({len(cookies)} cookie(s) extraído(s))"
        )
        return ResolvedDownload(url=direct_download_url, cookies=cookies)

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Erro ao fechar aba {tab_id}: {e}")


async def _resolve_akirabox_link_direct(
    normalized_url: str, max_retries: int
) -> ResolvedDownload:
    """Resolve link Akirabox usando HTTP direto + patchright para Turnstile."""
    logger.info(f"Resolvendo link Akirabox via HTTP direto: {normalized_url}")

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
                    f"({len(cookies)} cookie(s) extraído(s))"
                )
                return ResolvedDownload(url=direct_download_url, cookies=cookies)

            # A página do Akirabox é montada por JavaScript e só libera o link /download/
            # depois do Turnstile: o HTML bruto nunca o traz. Passar para o navegador real.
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
    raise RuntimeError(f"Não foi possível localizar o link direto de download do Akirabox: {normalized_url}")


async def resolve_1fichier_link(url: str, max_wait_seconds: int = 70) -> str:
    """
    Resolve um link compartilhado do 1fichier para a URL direta de download.

    Tenta primeiro pelo Kitsune (quando USE_KITSUNE=true). Se o Kitsune lançar erro,
    cai no engine do 1fichier-dl (sem navegador) via ``resolve_1fichier_link_engine``.
    """
    last_error: Optional[Exception] = None

    # Caminho com Kitsune (navegador Zen aberto com extensão).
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

    logger.info(f"Resolvendo link 1fichier no Zen Browser via Kitsune: {url}")
    tab_id = None

    try:
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        direct_download_url = None
        direct_host_re = re.compile(r"://(?:c-|a-|d-)[^/]*\.1fichier\.com/")

        # Aguarda o countdown de download do 1fichier (até 60 segundos)
        for _attempt in range(max(1, max_wait_seconds // 5)):
            await asyncio.sleep(5)

            # Só aceita o host temporário de arquivo (c-*/a-*.1fichier.com).
            # Qualquer outro link da página é propaganda/navegação.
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

            # Verifica se o countdown já acabou (botão não tem mais "disabled")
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
                f"Não foi possível localizar o link direto de download do 1fichier na página: {url}"
            )

        logger.info(f"Link direto resolvido com sucesso: {mask_url(direct_download_url)}")
        return direct_download_url

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Erro ao fechar aba {tab_id}: {e}")


async def resolve_1fichier_link_engine(
    url: str,
    timeout: int = 30,
    password: Optional[str] = None,
    proxy: Optional[str] = None,
) -> str:
    """
    Resolve um link compartilhado do 1fichier para a URL direta de download
    usando o engine do 1fichier-dl-cli, sem precisar de navegador (Kitsune/Zen).

    Retorna apenas a URL direta (link temporário de curta validade).
    Para download completo (resolve + transferência em um passo), use
    ``fichier_downloader.download_1fichier_file`` diretamente.
    """
    password = password or config.FICHIER_DL_PASSWORD or None
    proxy = proxy or config.FICHIER_DL_PROXY or None
    return await fichier_downloader.resolve_1fichier_direct_link(
        url=url,
        timeout=timeout,
        password=password,
        proxy=proxy,
    )


# Servidores de arquivo que podem aparecer nas páginas agregadoras do DownloadGamePS3.
_FILE_HOST_PATTERNS = (
    r"https?://(?:www\.)?1fichier\.com/\?[A-Za-z0-9]+(?:&[^\s\"'<>]*)?",
    r"https?://(?:www\.)?ranoz?\.gg/file/[A-Za-z0-9]+",
    r"https?://(?:www\.)?mediafire\.com/(?:file|file_premium|download)[^\s\"'<>]*",
    r"https?://(?:www\.)?mega\.nz/(?:file|folder)/[^\s\"'<>]+",
    r"https?://(?:www\.)?vikingfile\.com/[^\s\"'<>]+",
    r"https?://(?:www\.)?uptobox\.com/[^\s\"'<>]+",
)


def _extract_file_host_links(links: list[dict], text: str) -> list[str]:
    """Extrai links de hospedagem de arquivo do DOM e do texto visível da página."""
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
    """
    Acessa uma página do downloadgameps3.net/com e extrai o link real de download
    (1fichier, ranoz.gg, mediafire, etc.).

    Tenta primeiro pelo Kitsune (quando USE_KITSUNE=true). Se o Kitsune lançar erro,
    cai no método HTTP direto com FastForward para resolver encurtadores.
    """
    last_error: Optional[Exception] = None

    # Caminho com Kitsune (navegador Zen aberto com extensão).
    if config.USE_KITSUNE and _KITSUNE_AVAILABLE:
        try:
            return await _resolve_downloadgameps3_link_kitsune(url, max_retries)
        except Exception as exc:
            last_error = exc
            logger.warning(
                f"Kitsune falhou ao resolver DownloadGamePS3 ({exc}). "
                f"Tentando método HTTP direto..."
            )

    # Caminho sem Kitsune (HTTP direto + FastForward).
    try:
        return await _resolve_downloadgameps3_link_direct(url, max_retries)
    except Exception as exc:
        if last_error:
            raise RuntimeError(
                f"Falha ao resolver DownloadGamePS3 (Kitsune: {last_error}; direto: {exc})"
            ) from exc
        raise


async def _resolve_downloadgameps3_link_kitsune(url: str, max_retries: int) -> str:
    """Resolve página DownloadGamePS3 usando o Kitsune (Zen Browser)."""
    _ensure_kitsune()

    logger.info(f"Resolvendo página DownloadGamePS3 via Kitsune: {url}")
    tab_id = None

    try:
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        for _attempt in range(max_retries + 2):
            await asyncio.sleep(2)
            links = _page_links(tab_id)
            text = _page_text(tab_id)
            found = _extract_file_host_links(links, text)
            if found:
                logger.info(
                    f"Link de download encontrado na página DownloadGamePS3: {found[0][:80]}..."
                )
                return found[0]

            needs_user = _needs_human_check(tab_id)
            if needs_user:
                raise ResolverHumanCheckError(
                    f"DownloadGamePS3 exige verificação humana: {url}"
                )

        raise RuntimeError(
            f"Não foi possível encontrar link de download na página: {url}"
        )

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Erro ao fechar aba {tab_id}: {e}")


async def _resolve_downloadgameps3_link_direct(url: str, max_retries: int) -> str:
    """Resolve página DownloadGamePS3 usando HTTP direto + FastForward."""
    logger.info(f"Resolvendo página DownloadGamePS3 via HTTP direto: {url}")

    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            html = await _fetch_html(url, timeout=30.0)

            # Tentativa de resolver encurtador de link (FastForward logic)
            shortlink = resolve_shortlink(html, url)
            if shortlink:
                logger.info(f"Encurtador resolvido: {shortlink}")
                return shortlink

            links = _extract_links_from_html(html, url)
            text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
            found = _extract_file_host_links(links, text)
            if found:
                logger.info(
                    f"Link de download encontrado na página DownloadGamePS3: {found[0][:80]}..."
                )
                return found[0]

            last_error = RuntimeError(
                f"Nenhum link de hospedagem encontrado na tentativa {attempt + 1}"
            )
        except Exception as exc:
            last_error = exc
            logger.warning(f"Falha ao resolver DownloadGamePS3 (tentativa {attempt + 1}): {exc}")
            if attempt < max_retries:
                await asyncio.sleep(2.0)

    if last_error:
        raise last_error
    raise RuntimeError(f"Não foi possível encontrar link de download na página: {url}")


async def resolve_download_urls(
    url: str,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> list[ResolvedDownload]:
    """
    Resolve uma URL de download para uma ou mais URLs diretas.

    Pastas do Akirabox contêm vários arquivos e retornam uma lista; todo o resto
    retorna uma lista de um elemento.

    Retorna objetos ``ResolvedDownload`` contendo a URL direta e cookies de
    sessão (quando aplicável, ex: Akirabox com Turnstile resolvido). Para
    Akirabox com ``target_dir`` fornecido, o download é feito pelo navegador
    e o caminho do arquivo fica em ``downloaded_path``.
    """
    url_lower = url.lower()
    if "akirabox" in url_lower:
        if "/folder" in url_lower:
            # Pastas retornam apenas URLs (sem cookies, pois cada arquivo é resolvido individualmente)
            links = await resolve_akirabox_folder(url)
            return [ResolvedDownload(url=link) for link in links]
        result = await resolve_akirabox_link(
            url, target_dir=target_dir, custom_filename=custom_filename
        )
        return [result]

    if "1fichier" in url_lower:
        if config.FICHIER_DL_USE_ENGINE:
            try:
                direct = await resolve_1fichier_link_engine(url)
                return [ResolvedDownload(url=direct)]
            except Exception as exc:
                message = str(exc).lower()
                # Senha não é algo que o fallback via navegador resolva; falha rápido.
                if "senha" in message or "password" in message:
                    raise RuntimeError(
                        f"Arquivo 1fichier protegido por senha e a senha configurada "
                        f"(FICHIER_DL_PASSWORD) está ausente/incorreta: {exc}"
                    ) from exc
                logger.warning(f"Engine 1fichier-dl falhou ({exc}), tentando Kitsune/sem navegador.")
        direct = await resolve_1fichier_link(url)
        return [ResolvedDownload(url=direct)]

    if "downloadgameps3" in url_lower:
        direct = await resolve_downloadgameps3_link(url)
        return [ResolvedDownload(url=direct)]

    return [ResolvedDownload(url=url)]


async def resolve_download_url(
    url: str,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> ResolvedDownload:
    """
    Compatibilidade: resolve uma URL e retorna o primeiro link direto.

    Para pastas do Akirabox, use ``resolve_download_urls`` para obter todos os
    arquivos; esta função retorna apenas o primeiro.
    """
    resolved = await resolve_download_urls(url, target_dir=target_dir, custom_filename=custom_filename)
    if not resolved:
        raise RuntimeError(f"Nenhum link de download resolvido para: {url}")
    return resolved[0]
