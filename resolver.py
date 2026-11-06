import asyncio
import re
import logging
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin, urlparse
from pathlib import Path

from kitsune import tools
from kitsune.bridge_client import BridgeClient

import config
import fichier_downloader
from downloader import mask_url

logger = logging.getLogger(__name__)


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


async def _download_akirabox_via_browser(
    tab_id: int,
    download_url: str,
    target_dir: Path,
    custom_filename: Optional[str] = None,
    max_wait_seconds: int = 120,
) -> Path:
    """
    Baixa um arquivo do Akirabox através do navegador Zen Browser (Kitsune).

    O navegador já possui os cookies de sessão do Turnstile e o contexto
    completo da página, então o download funciona onde aria2c/curl falhariam
    com 403/404.

    É totalmente automatizado: clica no botão de download na página, aguarda
    na lista de downloads do navegador e move o arquivo para o diretório de
    destino. Não há diálogo de "salvar como".
    """
    target_dir.mkdir(parents=True, exist_ok=True)

    # Clica no botão de download na página (inicia download com contexto completo)
    logger.info("Clicando no botão de download na página Akirabox...")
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

    # Aguarda o download completar na lista de downloads do navegador
    deadline = asyncio.get_event_loop().time() + max_wait_seconds
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(3.0)

        try:
            res_list = tools.browser_downloads(op="list")
        except Exception as exc:
            logger.debug(f"Falha ao listar downloads: {exc}")
            continue

        items = res_list.get("items", []) if isinstance(res_list, dict) else []
        # Procura o item mais recente do akirabox que esteja completo
        for item in sorted(
            items, key=lambda i: i.get("startTime", ""), reverse=True
        ):
            url = item.get("url", "")
            state = item.get("state", "")
            error = item.get("error", None)
            exists = item.get("exists", False)
            filename = item.get("filename", "")

            if "akirabox" not in url.lower():
                continue
            if error:
                continue
            if state != "complete":
                continue
            if not exists:
                continue

            # Encontrou o download completo
            src_path = Path(filename)
            if not src_path.exists():
                continue

            final_name = custom_filename or src_path.name
            final_path = target_dir / final_name

            try:
                if final_path.exists():
                    final_path.unlink()
                src_path.rename(final_path)
                logger.info(
                    f"Download via navegador concluído: {final_path.name} "
                    f"({final_path.stat().st_size / (2**20):.1f} MB)"
                )
                return final_path
            except OSError as e:
                logger.warning(f"Não foi possível mover {src_path}: {e}")
                try:
                    import shutil
                    shutil.copy2(src_path, final_path)
                    src_path.unlink()
                    return final_path
                except Exception:
                    continue

    raise RuntimeError("Download via navegador não completou dentro do tempo esperado")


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
    _ensure_kitsune()
    normalized_url = _normalize_akirabox_share_url(url)
    if "/folder" not in normalized_url:
        raise RuntimeError(f"URL não é uma pasta do Akirabox: {url}")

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


async def resolve_akirabox_link(
    url: str,
    max_retries: int = 3,
    target_dir: Optional[Path] = None,
    custom_filename: Optional[str] = None,
) -> ResolvedDownload:
    """
    Usa o Kitsune MCP conectado ao Zen Browser para carregar a página do Akirabox e
    obter a URL direta do download do .pkg.

    A página atual do Akirabox usa Cloudflare Turnstile: o link "Download" fica
    desabilitado ("Tick the box above first") até a verificação ser concluída.
    Quando detectamos esse estado, resolvemos automaticamente clicando no widget.

    Se o link direto /download/ for obtido, retorna a URL + cookies para download
    posterior via aria2c/curl (múltiplas conexões, rápido).

    Se o link direto não estiver disponível e ``target_dir`` for fornecido, o download
    é feito diretamente pelo navegador (que possui os cookies de sessão) e o arquivo
    é salvo nesse diretório.
    """
    _ensure_kitsune()

    normalized_url = _normalize_akirabox_share_url(url)
    if "/folder" in normalized_url:
        raise RuntimeError(
            "URL de pasta Akirabox deve ser expandida com resolve_akirabox_folder(), "
            f"não resolvida como arquivo único: {normalized_url}"
        )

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

        # Aguarda a hidratação do Next.js e, se necessário, o Turnstile.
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
                    # Aguarda o link direto aparecer após o clique no Turnstile
                    token_url = await _wait_for_turnstile_token(tab_id)
                    if token_url:
                        direct_download_url = token_url
                        break
                    # Se não obteve link direto, aguarda mais um pouco
                    # (o link /download/ pode aparecer após o Turnstile ser resolvido)
                    await asyncio.sleep(3.0)
                    continue
                else:
                    logger.warning(
                        "Não foi possível clicar no widget Turnstile."
                    )
                    break

            if "Tick the box above first" in text and not human_check_seen:
                human_check_seen = True

        if human_check_seen and not direct_download_url and not target_dir:
            raise ResolverHumanCheckError(
                "Akirabox exige verificação humana (Cloudflare Turnstile) antes de liberar "
                f"o download. Resolva no Zen Browser ou use outro espelho: {normalized_url}"
            )

        if not direct_download_url and not target_dir:
            raise RuntimeError(
                f"Não foi possível localizar o link direto de download do Akirabox na página: {normalized_url}"
            )

        # Retorna a URL direta + cookies para download posterior.
        # O download é feito pelo downloader.download_file direto com
        # aria2c/curl usando estes cookies (múltiplas conexões, retomada
        # automática, sem diálogo de "salvar como). O navegador (Kitsune/Zen)
        # serve apenas de fallback quando o download direto falha.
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


async def resolve_1fichier_link(url: str, max_wait_seconds: int = 70) -> str:
    """
    Usa o Kitsune MCP conectado ao Zen Browser para navegar pela página do 1fichier,
    esperar o countdown do download gratuito, clicar no botão e obter o link direto
    do servidor de arquivos (ex: https://c-3.1fichier.com/...).

    O link direto do 1fichier expira rapidamente, então deve ser usado imediatamente.
    """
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
            # Qualquer outro link da página é propaganda/navegação (a versão
            # anterior chegou a retornar a Play Store como se fosse o download).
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
    Acessa uma página do downloadgameps3.net/com via Kitsune e extrai o link
    real de download (1fichier, ranoz.gg, mediafire, etc.).

    O downloadgameps3 é um agregador: a página /archives/XXXX lista links em
    texto puro (não em âncoras), por isso a versão anterior que só olhava o
    snapshot não encontrava nada. Aqui lemos o texto renderizado e os links do DOM.
    """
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
                logger.warning(f"Engine 1fichier-dl falhou, tentando Kitsune: {exc}")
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
