import asyncio
import re
import logging
from typing import Optional
from kitsune import tools
from kitsune.bridge_client import BridgeClient

logger = logging.getLogger(__name__)


def _ensure_kitsune():
    if not hasattr(tools, "client") or tools.client is None:
        tools.client = BridgeClient()


async def resolve_akirabox_link(url: str, max_retries: int = 3) -> str:
    """
    Usa o Kitsune MCP conectado ao Zen Browser para carregar a página do Akirabox,
    executar os scripts client-side de verificação e obter a URL direta do download do .pkg.
    """
    _ensure_kitsune()

    # Normaliza akirabox.com para akirabox.to para evitar redirect
    normalized_url = url.replace("akirabox.com", "akirabox.to")
    if not normalized_url.endswith("/file"):
        normalized_url = normalized_url.rstrip("/") + "/file"

    logger.info(f"Resolvendo link Akirabox no Zen Browser via Kitsune: {normalized_url}")
    tab_id = None

    try:
        # Abre nova aba em segundo plano
        tab_res = tools.browser_tabs(action="new", url=normalized_url, wait=True, timeout=20000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        direct_download_url = None

        # Aguarda a hidratação do Next.js e o surgimento do botão de download
        for attempt in range(max_retries + 5):
            await asyncio.sleep(1.5)
            snapshot = tools.browser_snapshot(tab_id=tab_id)
            snapshot_tree = str(snapshot.get("snapshot", ""))

            # Procura por links de download na árvore de acessibilidade
            # Ex: - link "Download" [ref=e24] \n - /url: "https://akirabox.com/download/..."
            match = re.search(r'link "Download"[^/]*\n\s*-\s*/url:\s*"([^"]+)"', snapshot_tree)
            if match:
                direct_download_url = match.group(1)
                break

            # Fallback regex para qualquer URL contendo /download/
            match_generic = re.search(r'https?://(?:download\.)?akirabox\.(?:com|to)/download/[^\s"\'<>]+', snapshot_tree)
            if match_generic:
                direct_download_url = match_generic.group(0)
                break

        if not direct_download_url:
            raise RuntimeError(f"Não foi possível localizar o link direto de download do Akirabox na página: {normalized_url}")

        logger.info(f"Link direto resolvido com sucesso: {direct_download_url[:80]}...")
        return direct_download_url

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
        # Abre nova aba em segundo plano
        tab_res = tools.browser_tabs(action="new", url=url, wait=True, timeout=30000)
        if not tab_res.get("ok"):
            raise RuntimeError(f"Falha ao abrir aba no Zen Browser: {tab_res}")

        tab_id = tab_res.get("tabId")
        if not tab_id:
            raise RuntimeError(f"ID da aba não retornado pelo Kitsune: {tab_res}")

        direct_download_url = None

        # Aguarda o countdown de download do 1fichier (até 60 segundos)
        for attempt in range(max_wait_seconds // 5):
            await asyncio.sleep(5)
            snapshot = tools.browser_snapshot(tab_id=tab_id)
            snapshot_tree = str(snapshot.get("snapshot", ""))

            # Procura por link direto de download (após o countdown acabar)
            # Ex: - link "Start your download" [ref=e5589] \n - /url: "https://c-3.1fichier.com/..."
            match = re.search(
                r'link "(Start your download|Download|download)"[^\n]*\n\s*-\s*/url:\s*"([^"]+)"',
                snapshot_tree,
            )
            if match:
                candidate = match.group(2)
                # Só aceita se não for a própria página do 1fichier
                if "1fichier.com" not in candidate:
                    direct_download_url = candidate
                    break

            # Fallback: procura por qualquer URL que não seja 1fichier.com (pode ser o servidor de download)
            match_generic = re.search(
                r'- /url:\s*"(https?://[^"\'<>]*?)"',
                snapshot_tree,
            )
            if match_generic:
                candidate = match_generic.group(1)
                if "1fichier.com" not in candidate and "akirabox" not in candidate:
                    direct_download_url = candidate
                    break

            # Verifica se o countdown já acabou (botão não tem mais "disabled")
            if "Free download in" not in snapshot_tree and "Start download" in snapshot_tree:
                # Botão pode estar habilitado, tenta clicar
                click_res = tools.browser_click(selector="#dlw", tab_id=tab_id)
                if click_res.get("ok"):
                    await asyncio.sleep(3)
                    # Tira novo snapshot para ver se apareceu o link direto
                    snapshot2 = tools.browser_snapshot(tab_id=tab_id)
                    snapshot_tree2 = str(snapshot2.get("snapshot", ""))
                    match2 = re.search(
                        r'- /url:\s*"(https?://[^"\'<>]*?)"',
                        snapshot_tree2,
                    )
                    if match2:
                        candidate2 = match2.group(1)
                        if "1fichier.com" not in candidate2:
                            direct_download_url = candidate2
                            break

        if not direct_download_url:
            raise RuntimeError(
                f"Não foi possível localizar o link direto de download do 1fichier na página: {url}"
            )

        logger.info(f"Link direto resolvido com sucesso: {direct_download_url[:80]}...")
        return direct_download_url

    finally:
        if tab_id:
            try:
                tools.browser_tabs(action="close", tab_id=tab_id)
            except Exception as e:
                logger.warning(f"Erro ao fechar aba {tab_id}: {e}")


async def resolve_download_url(url: str) -> str:
    """
    Resolve qualquer URL de download. Se for Akirabox ou 1fichier, passa pelo Kitsune.
    Se já for um link direto ou outro servidor, retorna diretamente.
    """
    url_lower = url.lower()
    if "akirabox" in url_lower:
        return await resolve_akirabox_link(url)
    elif "1fichier" in url_lower:
        return await resolve_1fichier_link(url)
    return url
