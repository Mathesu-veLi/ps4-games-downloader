"""Resolucao de encurtadores de link (FastForward logic ported to Python).

Implementa a logica do FastForward (https://github.com/FastForwardTeam/FastForward)
para resolver automaticamente encurtadores de link no HTML obtido via HTTP direto.

Nao depende de navegador ou extensao - apenas analisa o HTML e extrai o link real
usando as mesmas regras de bypass do FastForward.
"""

import base64
import logging
import re
from typing import Optional
from urllib.parse import urljoin, urlparse, unquote, urlsplit, parse_qs

logger = logging.getLogger(__name__)


def _is_good_link(link: str, current_url: str = "") -> bool:
    """Verifica se um link e valido e nao e um link interno/privado."""
    if not link or not isinstance(link, str):
        return False
    link = link.strip()
    if link.split("#")[0] == current_url.split("#")[0]:
        return False
    try:
        u = urlparse(unquote(link).strip().lower())
        if u.hostname in ("localhost", "[::1]"):
            return False
        if re.match(r"^127.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?).", u.hostname or ""):
            return False
        parts = (u.hostname or "").split(".")
        if len(parts) >= 2:
            if parts[0] == "10":
                return False
            if parts[0] == "172" and 16 <= int(parts[1]) <= 31:
                return False
            if parts[0] == "192" and parts[1] == "168":
                return False
        if u.scheme not in ("http", "https"):
            return False
    except Exception:
        return False
    return True


def _b64_decode(s: str) -> Optional[str]:
    """Decodifica uma string base64, adicionando padding se necessario."""
    try:
        s = s.strip()
        # Adiciona padding se necessario
        missing = len(s) % 4
        if missing:
            s += "=" * (4 - missing)
        return base64.urlsafe_b64decode(s).decode("utf-8")
    except Exception:
        return None


def _b64_decode_mod(s: str) -> Optional[str]:
    """Decodifica base64 com substituicoes de caracteres (como o FastForward faz)."""
    try:
        s = s.replace("%2D", "-").replace("%5F", "_").replace("%2E", ".").replace("%21", "!").replace("%7E", "~")
        s = s.replace("%2A", "*").replace("%27", "'").replace("%28", "(").replace("%29", ")")
        return _b64_decode(s)
    except Exception:
        return None


def resolve_shortlink(html: str, current_url: str) -> Optional[str]:
    """Tenta resolver um encurtador de link no HTML.

    Args:
        html: O HTML da pagina do encurtador.
        current_url: A URL atual da pagina.

    Returns:
        A URL direta resolvida, ou None se nao conseguiu resolver.
    """
    if not html:
        return None

    parsed = urlparse(current_url)
    hostname = (parsed.hostname or "").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]

    path = parsed.path or "/"
    query = parsed.query

    # =========================================================================
    # 1. Verificar regras baseadas em hostname (domainBypass do FastForward)
    # =========================================================================

    result = _try_domain_bypasses(html, current_url, hostname, path, query)
    if result:
        return result

    # =========================================================================
    # 2. Verificar regras baseadas em href (hrefBypass do FastForward)
    # =========================================================================

    result = _try_href_bypasses(html, current_url, hostname, path, query)
    if result:
        return result

    # =========================================================================
    # 3. Regras gerais que funcionam para qualquer encurtador
    # =========================================================================

    result = _try_generic_bypasses(html, current_url, hostname, path, query)
    if result:
        return result

    return None


def _try_domain_bypasses(html: str, current_url: str, hostname: str, path: str, query: str) -> Optional[str]:
    """Tenta regras de bypass baseadas em dominio (equivalente a domainBypass)."""

    # adf.ly ysmm decoding
    if hostname in ("adf.ly",) or "adf.ly" in hostname:
        # ysmm decoding (simplificado)
        ysmm_match = re.search(r"""ysmm\s*=\s*["']\s*([^"']+)\s*["']""", html)
        if ysmm_match:
            ysmm = ysmm_match.group(1)
            decoded = _decode_ysmm(ysmm)
            if decoded and _is_good_link(decoded, current_url):
                return decoded

    # adf.ly locked page
    if path == "/ad/locked" and "countdown" in html:
        a_match = re.search(r"""<a[^>]+href=["']([^"']+)["']""", html)
        if a_match:
            link = a_match.group(1)
            if _is_good_link(link, current_url):
                return link

    # adf.ly pre-redirect
    if path.startswith("/redirecting/") and "For your safety" in html:
        a_match = re.search(r"""<a[^>]+href=["']([^"']+)["']""", html)
        if a_match:
            link = a_match.group(1)
            if _is_good_link(link, current_url):
                return link

    # adf.ly enable notifications
    if "adfly_bar" in html:
        urlb_match = re.search(r"""urlbs*=s*['"]([^'"]+)['"]""", html)
        if urlb_match:
            link = urlb_match.group(1)
            if _is_good_link(link, current_url):
                return link

    # ouo.io / ouo.press
    if hostname in ("ouo.io", "ouo.press") or "ouo." in hostname:
        # Form submission
        form_match = re.search(r"""<form[^>]+action=["']([^"']+)["']""", html)
        if form_match:
            action = form_match.group(1)
            if action and action != "/":
                absolute = urljoin(current_url, action)
                if _is_good_link(absolute, current_url):
                    return absolute

    # cpmlink.net
    if hostname == "cpmlink.net":
        btn_match = re.search(r"""<a[^>]+id=["']btn-main["'][^>]+href=["']([^"']+)["']""", html)
        if btn_match:
            link = btn_match.group(1)
            if _is_good_link(link, current_url):
                return link

    # linkvertise.com / link-to.net
    if "linkvertise" in hostname or "link-to.net" in hostname:
        # r= parameter base64
        r_param = parse_qs(query).get("r")
        if r_param:
            decoded = _b64_decode_mod(r_param[0])
            if decoded and _is_good_link(decoded, current_url):
                return decoded

    # adfly / adfoc.us
    if "adfoc.us" in hostname:
        skip_match = re.search(r"""<a[^>]+class=["']skip["'][^>]+href=["']([^"']+)["']""", html)
        if skip_match:
            link = skip_match.group(1)
            if _is_good_link(link, current_url):
                return link

    # shorte.st / ceesty / corneey
    if "sh.st" in hostname or "ceesty.com" in hostname or "corneey.com" in hostname:
        block_match = re.search(r"""data-translate=["']block_headline["']""", html)
        if block_match:
            # Troca hostname para ceesty.com (que nao tem bloqueio)
            new_hostname = "ceesty.com"
            new_url = current_url.replace(hostname, new_hostname)
            if _is_good_link(new_url, current_url):
                return new_url

    # soralink wordpress plugin
    if "sorasubmit" in html:
        submit_match = re.search(r"""<button[^>]+class=["']sorasubmit["']""", html)
        if submit_match:
            # Form submission - procurar form#landing
            form_match = re.search(r"""<form[^>]+id=["']landing["'][^>]+action=["']([^"']+)["']""", html)
            if form_match:
                action = form_match.group(1)
                absolute = urljoin(current_url, action)
                if _is_good_link(absolute, current_url):
                    return absolute

    # wpsafelink
    if "wpsafelink" in html or "wpsafe" in html:
        # wpsafe-link div with base64 encoded safelink_redirect
        wpsafe_match = re.search(r"""safelink_redirect=([^&"']+)""", html)
        if wpsafe_match:
            decoded = _b64_decode_mod(wpsafe_match.group(1))
            if decoded:
                try:
                    import json
                    obj = json.loads(decoded)
                    if "safelink" in obj and _is_good_link(obj["safelink"], current_url):
                        return obj["safelink"]
                except Exception:
                    pass

        # wpsafe-go parameter
        go_param = parse_qs(query).get("go")
        if go_param:
            decoded = _b64_decode_mod(go_param[0])
            if decoded and _is_good_link(decoded, current_url):
                return decoded

    # Generic safelink_redirect parameter
    safelink_param = parse_qs(query).get("safelink_redirect")
    if safelink_param:
        decoded = _b64_decode_mod(safelink_param[0])
        if decoded and _is_good_link(decoded, current_url):
            return decoded

    # Generic url parameter (base64 or raw)
    url_param = parse_qs(query).get("url")
    if url_param:
        link = url_param[0]
        # Tentar decodificar como base64
        decoded = _b64_decode_mod(link)
        if decoded and _is_good_link(decoded, current_url):
            return decoded
        # Ou usar diretamente se for http
        if _is_good_link(link, current_url):
            return link

    # go parameter
    go_param = parse_qs(query).get("go")
    if go_param:
        decoded = _b64_decode_mod(go_param[0])
        if decoded and _is_good_link(decoded, current_url):
            return decoded

    # dest parameter
    dest_param = parse_qs(query).get("dest")
    if dest_param:
        decoded = _b64_decode_mod(dest_param[0])
        if decoded and _is_good_link(decoded, current_url):
            return decoded

    # target parameter
    target_param = parse_qs(query).get("target")
    if target_param:
        decoded = _b64_decode_mod(target_param[0])
        if decoded and _is_good_link(decoded, current_url):
            return decoded

    return None


def _try_href_bypasses(html: str, current_url: str, hostname: str, path: str, query: str) -> Optional[str]:
    """Tenta regras de bypass baseadas em href (equivalente a hrefBypass)."""

    # linkvertise safe_in
    if "linkvertise" in hostname:
        # Procurar links de download direto no HTML
        dl_links = re.findall(r"""href=["']([^"']*download[^"']*)["']""", html, re.I)
        for link in dl_links:
            absolute = urljoin(current_url, link)
            if _is_good_link(absolute, current_url) and "linkvertise" not in absolute:
                return absolute

    # Generic: procurar por links que pareçam ser de download direto
    # (links que não apontam para o próprio domínio do encurtador)
    all_links = re.findall(r"""<a[^>]+href=["']([^"']+)["']""", html)
    for link in all_links:
        absolute = urljoin(current_url, link)
        link_hostname = urlparse(absolute).hostname or ""
        if link_hostname != hostname and _is_good_link(absolute, current_url):
            # Evitar links comuns de navegacao/anuncio
            skip_keywords = ["login", "register", "signup", "contact", "about", "privacy", "terms", "ad", "ads"]
            if not any(kw in absolute.lower() for kw in skip_keywords):
                return absolute

    return None


def _try_generic_bypasses(html: str, current_url: str, hostname: str, path: str, query: str) -> Optional[str]:
    """Tenta regras genericas que funcionam para qualquer encurtador."""

    # Meta refresh
    meta_match = re.search(r"""<meta[^>]+http-equiv=["']refresh["'][^>]+content=["'][^"]*;url=([^"']+)["']""", html, re.I)
    if meta_match:
        link = meta_match.group(1)
        absolute = urljoin(current_url, link)
        if _is_good_link(absolute, current_url):
            return absolute

    # Meta refresh alternativo
    meta_match2 = re.search(r"""<meta[^>]+content=["'][^"]*;url=([^"']+)["'][^>]+http-equiv=["']refresh["']""", html, re.I)
    if meta_match2:
        link = meta_match2.group(1)
        absolute = urljoin(current_url, link)
        if _is_good_link(absolute, current_url):
            return absolute

    # JavaScript window.location assignment
    loc_match = re.search(r"""window.locations*=s*["']([^"']+)["']""", html)
    if loc_match:
        link = loc_match.group(1)
        absolute = urljoin(current_url, link)
        if _is_good_link(absolute, current_url):
            return absolute

    # JavaScript location.href assignment
    href_match = re.search(r"""location.hrefs*=s*["']([^"']+)["']""", html)
    if href_match:
        link = href_match.group(1)
        absolute = urljoin(current_url, link)
        if _is_good_link(absolute, current_url):
            return absolute

    # Base64 encoded URLs in common parameter names
    for param_name in ("url", "link", "target", "dest", "go", "u", "file", "download"):
        param_val = parse_qs(query).get(param_name)
        if param_val:
            decoded = _b64_decode_mod(param_val[0])
            if decoded and _is_good_link(decoded, current_url):
                return decoded

    # Look for base64 in common HTML attributes
    b64_patterns = [
        r"""data-url=["']([^"']+)["']""",
        r"""data-link=["']([^"']+)["']""",
        r"""data-target=["']([^"']+)["']""",
        r"""data-href=["']([^"']+)["']""",
    ]
    for pattern in b64_patterns:
        match = re.search(pattern, html)
        if match:
            val = match.group(1)
            decoded = _b64_decode_mod(val)
            if decoded and _is_good_link(decoded, current_url):
                return decoded
            if _is_good_link(val, current_url):
                return val

    # Look for direct download links (common file extensions)
    dl_links = re.findall(r"""href=["']([^"']*.(?:pkg|rar|zip|7z|exe|iso|bin|iso|img))["']""", html, re.I)
    for link in dl_links:
        absolute = urljoin(current_url, link)
        if _is_good_link(absolute, current_url):
            return absolute

    # Look for scripts with encoded URLs
    # Pattern: var url = "base64string" or similar
    script_b64 = re.search(r"""(?:var|let|const)s+w+s*=s*["']([A-Za-z0-9+/=]{20,})["']""", html)
    if script_b64:
        decoded = _b64_decode_mod(script_b64.group(1))
        if decoded and _is_good_link(decoded, current_url):
            return decoded

    return None


def _decode_ysmm(ysmm: str) -> Optional[str]:
    """Decodifica o parametro ysmm do adf.ly."""
    try:
        a = ""
        m = ""
        x = ""
        for i in range(len(ysmm)):
            if i % 2 == 0:
                a += ysmm[i]
            else:
                x = ysmm[i] + x
        r = a + x
        a = list(r)
        for i in range(len(a)):
            if a[i].isdigit():
                for R in range(i + 1, len(a)):
                    if a[R].isdigit():
                        S = int(a[i]) ^ int(a[R])
                        if S < 10:
                            a[i] = str(S)
                            i = R
                            R = len(a)
                            break
        r = "".join(a)
        r = base64.b64decode(r).decode("utf-8")
        # Remove prefixo e sufixo (16 bytes cada)
        r = r[len(r) - (len(r) - 16):]  # Isso fica vazio, correcao:
        # Na verdade: r = r[16:-16] (remove 16 do inicio e 16 do fim)
        if len(r) > 32:
            r = r[16:-16]
        return r if _is_good_link(r, "") else None
    except Exception:
        return None


def resolve_shortlinks_in_html(html: str, current_url: str, max_iterations: int = 5) -> str:
    """Tenta resolver encurtadores iterativamente.

    Alguns encurtadores encadeiam multiplos redirecionamentos. Esta funcao
    tenta resolver ate max_iterations vezes.

    Args:
        html: O HTML da pagina.
        current_url: A URL atual.
        max_iterations: Numero maximo de iteracoes.

    Returns:
        A URL final resolvida, ou a URL original se nao conseguiu resolver.
    """
    url = current_url
    for _ in range(max_iterations):
        resolved = resolve_shortlink(html, url)
        if resolved and resolved != url:
            url = resolved
            # Para o proximo iterate, precisariamos do HTML da nova URL
            # Mas como so temos o HTML atual, paramos aqui
            break
    return url
