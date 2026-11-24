"""Link shortener resolution (FastForward logic ported to Python).

Implements FastForward (https://github.com/FastForwardTeam/FastForward)
logic to automatically resolve link shorteners in HTML obtained via direct HTTP.

Does not depend on a browser or extension - just parses the HTML and extracts the real link
using the same FastForward bypass rules.
"""

import base64
import logging
import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

logger = logging.getLogger(__name__)


def _is_good_link(link: str, current_url: str = "") -> bool:
    """Checks if a link is valid and not an internal/private link."""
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
    """Decodes a base64 string, adding padding if necessary."""
    try:
        s = s.strip()
        # Adds padding if necessary
        missing = len(s) % 4
        if missing:
            s += "=" * (4 - missing)
        return base64.urlsafe_b64decode(s).decode("utf-8")
    except Exception:
        return None


def _b64_decode_mod(s: str) -> Optional[str]:
    """Decodes base64 with character substitutions (like FastForward does)."""
    try:
        s = s.replace("%2D", "-").replace("%5F", "_").replace("%2E", ".").replace("%21", "!").replace("%7E", "~")
        s = s.replace("%2A", "*").replace("%27", "'").replace("%28", "(").replace("%29", ")")
        return _b64_decode(s)
    except Exception:
        return None


def resolve_shortlink(html: str, current_url: str) -> Optional[str]:
    """Attempts to resolve a link shortener in the HTML.

    Args:
        html: The HTML of the shortener page.
        current_url: The current page URL.

    Returns:
        The resolved direct URL, or None if it could not be resolved.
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
    # 1. Check hostname-based rules (FastForward domainBypass)
    # =========================================================================

    result = _try_domain_bypasses(html, current_url, hostname, path, query)
    if result:
        return result

    # =========================================================================
    # 2. Check href-based rules (FastForward hrefBypass)
    # =========================================================================

    result = _try_href_bypasses(html, current_url, hostname, path, query)
    if result:
        return result

    # =========================================================================
    # 3. General rules that work for any shortener
    # =========================================================================

    result = _try_generic_bypasses(html, current_url, hostname, path, query)
    if result:
        return result

    return None


def _try_domain_bypasses(html: str, current_url: str, hostname: str, path: str, query: str) -> Optional[str]:
    """Attempts domain-based bypass rules (equivalent to domainBypass)."""

    # adf.ly ysmm decoding
    if hostname in ("adf.ly",) or "adf.ly" in hostname:
        # ysmm decoding (simplified)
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
            # Swaps hostname to ceesty.com (which has no blocking)
            new_hostname = "ceesty.com"
            new_url = current_url.replace(hostname, new_hostname)
            if _is_good_link(new_url, current_url):
                return new_url

    # soralink wordpress plugin
    if "sorasubmit" in html:
        submit_match = re.search(r"""<button[^>]+class=["']sorasubmit["']""", html)
        if submit_match:
            # Form submission - look for form#landing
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
        # Try decoding as base64
        decoded = _b64_decode_mod(link)
        if decoded and _is_good_link(decoded, current_url):
            return decoded
        # Or use directly if http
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
    """Attempts href-based bypass rules (equivalent to hrefBypass)."""

    # linkvertise safe_in
    if "linkvertise" in hostname:
        # Look for direct download links in HTML
        dl_links = re.findall(r"""href=["']([^"']*download[^"']*)["']""", html, re.I)
        for link in dl_links:
            absolute = urljoin(current_url, link)
            if _is_good_link(absolute, current_url) and "linkvertise" not in absolute:
                return absolute

    # Generic: look for links that appear to be direct download
    # (links that do not point to the shortener's own domain)
    all_links = re.findall(r"""<a[^>]+href=["']([^"']+)["']""", html)
    for link in all_links:
        absolute = urljoin(current_url, link)
        link_hostname = urlparse(absolute).hostname or ""
        if link_hostname != hostname and _is_good_link(absolute, current_url):
            # Avoid common navigation/ad links
            skip_keywords = ["login", "register", "signup", "contact", "about", "privacy", "terms", "ad", "ads"]
            if not any(kw in absolute.lower() for kw in skip_keywords):
                return absolute

    return None


def _try_generic_bypasses(html: str, current_url: str, hostname: str, path: str, query: str) -> Optional[str]:
    """Attempts generic rules that work for any shortener."""

    # Meta refresh
    meta_match = re.search(r"""<meta[^>]+http-equiv=["']refresh["'][^>]+content=["'][^"]*;url=([^"']+)["']""", html, re.I)
    if meta_match:
        link = meta_match.group(1)
        absolute = urljoin(current_url, link)
        if _is_good_link(absolute, current_url):
            return absolute

    # Alternative meta refresh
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
    """Decodes the adf.ly ysmm parameter."""
    try:
        a = ""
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
        # Remove prefix and suffix (16 bytes each)
        r = r[len(r) - (len(r) - 16):]  # This would be empty, correction:
        # Actually: r = r[16:-16] (remove 16 from the start and 16 from the end)
        if len(r) > 32:
            r = r[16:-16]
        return r if _is_good_link(r, "") else None
    except Exception:
        return None
