"""Compaction and formatting of candidate posts sent to the LLM and to the log."""
import re
from typing import Dict, List, Tuple

from bs4 import BeautifulSoup, NavigableString

# Elements that never contribute useful data for choosing the game version.
_DROP_TAGS = (
    "script", "style", "noscript", "iframe", "svg", "button", "ins", "figure",
    "form", "input", "select", "textarea",
)
# Classes/IDs indicating comment blocks, social networks, sidebar, ads, navigation.
_DROP_CLASS_HINTS = (
    "wpdiscuz", "comment", "comments", "reply", "share", "social", "sidebar",
    "advert", "adsbygoogle", "breadcrumb", "author-box", "post-navigation",
    "related", "popular", "newsletter", "widget", "menu", "nav", "header",
    "footer", "search", "tag", "category",
)
# Download domains worth keeping as explicit links.
_DOWNLOAD_DOMAINS = (
    "akirabox.com", "akirabox.to", "1fichier.com", "vikingfile.com",
    "downloadgameps3.net", "mediafire.com", "mega.nz", "uptobox.com",
)


def compact_html_for_llm(html: str, max_chars: int = 40000) -> str:
    """
    Reduces the game page HTML to the essentials for the LLM to choose the version:
    - Removes scripts, styles, iframes, buttons, forms, figures.
    - Removes comment blocks, social networks, sidebar, advertising, navigation.
    - Converts known download links into "label <url>"; removes the rest.
    - Extracts only visible text (titles, paragraphs, list items, tables).
    - Truncates to max_chars, preserving the most relevant information.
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

    # Simplifies links: keeps only download domains, with explicit URL.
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
        body = body[:max_chars] + "\n[...content truncated...]"

    return body.strip()


# --------------------------------------------------------------------------- #
# Structured formatting (used in the LLM prompt and in the log)
# --------------------------------------------------------------------------- #

_META_KEYS = {
    "NAME": "name", "LANGUAGES": "languages", "LANGUAGE": "languages",
    "RELEASE": "year", "GENRE": "genre",
}
_HEADER_RE = re.compile(r"^([A-Z]{4}\d{5})\s*[–-]\s*([A-Z]{2,5})\b\s*(?:\((v?[\d.]+)\))?\s*(.*)$")
_URL_RE = re.compile(r"<(https?://[^>\s]+)>")
_CREDIT_RE = re.compile(r"^(?:Thanks?|By)\b[\s@:]*(.*)$", re.I)
_PASSWORD_RE = re.compile(r"^Password\b([^:]*):\s*(.+)$", re.I)
_LANGUAGE_RE = re.compile(r"^(?:Voice|VO\b|Languages?|Screen Languages|Audio|Subtitles?|Text\b|Menu)", re.I)
_INSTALL_RE = re.compile(r"^(?:Guide )?Install\b[^:]*:\s*(.+)$", re.I)
_NOTE_RE = re.compile(r"^Note\s*:\s*(.+)$", re.I)
_UNLINKED_ITEM_RE = re.compile(r"^(?:Game|Update|DLC)\b[^:]*:", re.I)
_SKIP_RE = re.compile(r"^(?:[—–\-_=\s]{3,}|Download|\(\s*Guide Download.*|Game Play Video.*)$", re.I)
_AFFILIATE_RE = re.compile(r"[&?]af=\d+")
_MAX_NOTE_CHARS = 100  # text larger than that without links is game synopsis, not download information

# Host preference order (Akirabox first); aggregators last.
_HOSTS = (
    ("akirabox", "Akirabox"), ("1fichier", "1fichier"), ("vikingfile", "VikingFile"),
    ("mediafire", "MediaFire"), ("mega.nz", "MEGA"), ("uptobox", "Uptobox"),
    ("downloadgameps3", "downloadgameps3"),
)


def _format_link(url: str) -> Tuple[int, str]:
    """Returns (priority, '[Host] url') with the affiliate parameter removed."""
    url = _AFFILIATE_RE.sub("", url)
    for priority, (needle, label) in enumerate(_HOSTS):
        if needle in url:
            folder = " (folder)" if "/folder" in url or "/dir/" in url else ""
            return priority, f"[{label}{folder}] {url}"
    return len(_HOSTS), f"[{url.split('/')[2]}] {url}"


def _format_links(urls: List[str]) -> str:
    unique = list(dict.fromkeys(_AFFILIATE_RE.sub("", u) for u in urls))
    return " | ".join(text for _, text in sorted(_format_link(u) for u in unique))


_FORMATTED_LINK_RE = re.compile(r"\[([^\]]+)\]\s+(https?://[^\s|]+)")


def alternative_links(formatted: str, url: str) -> List[str]:
    """Other hosts listed for the same item as ``url``, best host first.

    Reads the formatted item lines (``Label: [Akirabox] url | [1fichier] url``) and
    returns the other links of the line that contains ``url``: the same file on another
    host, to use when the chosen one is dead. Folders are left out, as they hold
    several files and are not a replacement for a single one.
    """
    url = _AFFILIATE_RE.sub("", url)
    for line in formatted.splitlines():
        if url not in line:
            continue
        found = _FORMATTED_LINK_RE.findall(line)
        return [link for label, link in found if link != url and "(folder)" not in label]
    return []


def _parse_blocks(text: str) -> Tuple[Dict[str, str], List[dict], int]:
    """Splits the compacted text into game info and per-version blocks (CUSA/region)."""
    meta: Dict[str, str] = {}
    blocks: List[dict] = []
    dropped = 0

    def current() -> dict:
        if not blocks:
            blocks.append({"header": None, "entries": []})
        return blocks[-1]

    lines = [" ".join(line.split()) for line in text.splitlines()]
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line or _SKIP_RE.match(line):
            continue
        if line in _META_KEYS and index < len(lines):
            meta[_META_KEYS[line]] = lines[index]
            index += 1
            continue

        header = _HEADER_RE.match(line)
        if header:
            code, region, version, extra = header.groups()
            extra = extra.strip("() ")
            version = f"v{version.lstrip('v')}" if version else ""
            last = blocks[-1] if blocks else None
            same = last and last["header"] and last["header"][:2] == (code, region)
            has_items = last and any(kind == "item" for kind, _ in last["entries"])
            if same and not has_items and (not version or not last["header"][2] or version == last["header"][2]):
                last["header"] = (code, region, version or last["header"][2], extra or last["header"][3])
            else:
                blocks.append({"header": (code, region, version, extra), "entries": []})
            continue

        credit = _CREDIT_RE.match(line)
        if credit:
            current()["entries"].append(("source", credit.group(1).strip()))
            continue

        urls = _URL_RE.findall(line)
        if urls and ":" in line:
            label = line.split(":", 1)[0].strip()
            label = "Base game" if label.lower() == "game" else label
            current()["entries"].append(("item", f"{label}: {_format_links(urls)}"))
            continue

        password = _PASSWORD_RE.match(line)
        if password:  # "Password unlock"/"Password unrar" keep the label
            kind = " ".join(("password", password.group(1).strip())).strip()
            current()["entries"].append((kind, password.group(2).strip()))
            continue

        for regex, kind in ((_INSTALL_RE, "installation"), (_NOTE_RE, "note")):
            matched = regex.match(line)
            if matched:
                current()["entries"].append((kind, matched.group(1).strip()))
                break
        else:
            if _LANGUAGE_RE.match(line):
                current()["entries"].append(("languages", line.replace(" : ", ": ")))
            elif urls or _UNLINKED_ITEM_RE.match(line) or len(line) <= 3 or len(line) > _MAX_NOTE_CHARS:
                dropped += 1  # item without direct link, leftover phrase or synopsis
            else:
                current()["entries"].append(("note", line))
    return meta, blocks, dropped


def format_candidate(index: int, title: str, url: str, text: str) -> str:
    """Formats a candidate post (already compacted text) into readable blocks per version.

    If nothing can be structured, returns the compacted text under the same header,
    so as never to lose information.
    """
    meta, blocks, _ = _parse_blocks(text)
    name = meta.get("name") or title
    out = [f"=== CANDIDATE {index}: {name} ===", f"URL: {url}"]
    ficha = [f"{key} {meta[key]}" for key in ("languages", "year", "genre") if key in meta]
    if ficha:
        out.append("Info: " + " | ".join(ficha))

    if not any(block["entries"] for block in blocks):
        out.append(text.strip())
        return "\n".join(out) + "\n"

    for block in blocks:
        if not block["entries"]:
            continue
        header = block["header"]
        if header:
            code, region, version, extra = header
            out.append("\n[" + " · ".join(part for part in (code, region, version, extra) if part) + "]")
        else:
            out.append("\n[general]")
        for kind, value in block["entries"]:
            if kind in ("item", "languages"):
                out.append(f"  {value}")
            else:
                out.append(f"  {kind.capitalize()}: {value}")
    return "\n".join(out) + "\n"
