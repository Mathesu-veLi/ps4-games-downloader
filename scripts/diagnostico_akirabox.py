#!/usr/bin/env python3
"""Diagnostica o que o servidor responde a cada combinação de cliente/cabeçalhos.

Resolve um link do Akirabox (ou usa --direct-url) e testa, só até a primeira resposta,
variações de ferramenta (curl/aria2c), User-Agent, cookies e Accept. Nenhum arquivo
grande é baixado: o curl aborta ao receber os cabeçalhos e o aria2c é interrompido
após alguns segundos. Tokens e valores de cookie não são impressos.

Uso:
    python scripts/diagnostico_akirabox.py "<URL da página do Akirabox>" \\
        --browser-ua "<navigator.userAgent do Zen>"
    python scripts/diagnostico_akirabox.py --direct-url "<link direto>" [--cookie nome=valor]
"""
import argparse
import asyncio
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import downloader  # noqa: E402

ARIA2_ACCEPT = "*/*,application/metalink4+xml,application/metalink+xml"
ARIA2_SECONDS = 8  # se o aria2c segue rodando depois disso, o servidor o aceitou


async def run(cmd: list[str], timeout: float):
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return None, ""
    return process.returncode, out.decode("utf-8", errors="replace")


async def curl_case(url, referer, ua, cookies, accept) -> str:
    cmd = [
        "curl", "-sS", "-L", "--max-filesize", "1", "--connect-timeout", "20", "--max-time", "30",
        "-A", ua, "-e", referer, "-H", f"Accept: {accept}",
        "-o", os.devnull, "-w", "\nSTATUS:%{http_code}\n",
    ]
    if cookies:
        cmd += ["-H", "Cookie: " + "; ".join(f"{k}={v}" for k, v in cookies.items())]
    code, out = await run(cmd + [url], 45)
    match = re.search(r"STATUS:(\d+)", out or "")
    return f"HTTP {match.group(1)}" if match else f"sem resposta (curl saiu com {code})"


async def aria2_case(cmd: list[str]) -> str:
    """Roda o aria2c por poucos segundos; se seguir rodando, o servidor o aceitou."""
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env=downloader._aria2_env(),
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ARIA2_SECONDS
    lines: list[str] = []
    progress = ""
    try:
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), max(deadline - loop.time(), 0.01))
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            lines.append(text)
            if "CN:" in text:
                progress = text
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        detail = re.search(r"CN:(\d+).*?DL:(\S+)", progress)
        extra = f" - {detail.group(1)} conexões, {detail.group(2)}/s" if detail else ""
        return "aceito (o download começou; interrompido pelo diagnóstico)" + extra
    await process.wait()
    status = downloader.STATUS_REGEX.search("\n".join(lines))
    if status:
        return f"HTTP {status.group(1)} (aria2c saiu com código {process.returncode})"
    return "concluído" if process.returncode == 0 else f"falhou sem status HTTP (código {process.returncode})"


def aria2_cmd(url, tmp, referer, ua, cookies, browser_like: bool) -> list[str]:
    if browser_like:  # exatamente o que o downloader do projeto envia hoje
        cmd = downloader._build_aria2c_cmd(url, Path(tmp), "diag.bin", 8, 8, referer, cookies)
        cmd = [f"--user-agent={ua}" if a.startswith("--user-agent=") else a for a in cmd]
        return cmd[:-1] + ["--max-tries=1", "--timeout=20", "--summary-interval=1", cmd[-1]]
    cmd = [  # aria2c "de fábrica": Accept de metalink + Want-Digest
        "aria2c", "-d", tmp, "-o", "diag.bin", "-x", "8", "-s", "8", "--max-tries=1",
        "--connect-timeout=15", "--timeout=20", "--console-log-level=notice",
        "--enable-color=false", "--summary-interval=1", "--file-allocation=none",
        f"--user-agent={ua}", f"--referer={referer}",
    ]
    if cookies:
        cmd.append("--header=Cookie: " + "; ".join(f"{k}={v}" for k, v in cookies.items()))
    return cmd + [url]


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("page_url", nargs="?", help="URL da página do Akirabox (resolvida no navegador)")
    parser.add_argument("--direct-url", help="usa este link direto em vez de resolver a página")
    parser.add_argument("--cookie", action="append", default=[], metavar="NOME=VALOR",
                        help="cookie extra para o modo --direct-url (repetível)")
    parser.add_argument("--browser-ua", help="User-Agent real do navegador (navigator.userAgent)")
    args = parser.parse_args()
    if not args.page_url and not args.direct_url:
        parser.error("informe a URL da página ou --direct-url")
    for tool in ("curl", "aria2c"):
        if not shutil.which(tool):
            sys.exit(f"{tool} não encontrado no PATH")

    if args.direct_url:
        url = args.direct_url
        cookies = dict(c.split("=", 1) for c in args.cookie if "=" in c)
    else:
        import resolver  # só aqui: exige o navegador (Kitsune/Zen)
        resolved = (await resolver.resolve_download_urls(args.page_url, target_dir=None, custom_filename="arquivo"))[0]
        url, cookies = resolved.url, dict(resolved.cookies or {})

    referer = downloader._referer_for(url)
    print(f"Link: {downloader.mask_url(url)}")
    print(f"Cookies recebidos do navegador: {', '.join(cookies) or 'nenhum'}")
    print(f"User-Agent do projeto: {downloader.USER_AGENT}")
    print(f"User-Agent do navegador: {args.browser_ua or '(não informado)'}\n")

    fixed = downloader.USER_AGENT
    cases = [
        ("curl | UA do projeto | com cookies", curl_case(url, referer, fixed, cookies, "*/*")),
        ("curl | UA do projeto | sem cookies", curl_case(url, referer, fixed, {}, "*/*")),
        ("curl | UA do projeto | Accept de metalink", curl_case(url, referer, fixed, cookies, ARIA2_ACCEPT)),
    ]
    if args.browser_ua:
        cases += [
            ("curl | UA do navegador | com cookies", curl_case(url, referer, args.browser_ua, cookies, "*/*")),
            ("curl | UA do navegador | sem cookies", curl_case(url, referer, args.browser_ua, {}, "*/*")),
        ]
    results = []
    for label, coro in cases:
        results.append((label, await coro))

    tmp = tempfile.mkdtemp(prefix="diag-akirabox-")
    try:
        aria_cases = [
            ("aria2c de fábrica | UA do projeto | com cookies", aria2_cmd(url, tmp, referer, fixed, cookies, False)),
            ("aria2c do projeto (cabeçalhos de navegador) | UA do projeto | com cookies",
             aria2_cmd(url, tmp, referer, fixed, cookies, True)),
            ("aria2c do projeto | UA do projeto | sem cookies", aria2_cmd(url, tmp, referer, fixed, {}, True)),
        ]
        # O gateway do Akirabox redireciona para uma URL assinada do CDN: o curl obtém essa URL
        # e o aria2c é testado direto nela, como o downloader do projeto faz.
        cdn = await downloader._probe_with_curl(url, referer, cookies)
        if cdn.ok and cdn.final_url != url:
            print(f"URL final do CDN (via curl): {downloader.mask_url(cdn.final_url)}\n")
            aria_cases += [
                ("aria2c de fábrica | direto na URL do CDN (via curl)",
                 aria2_cmd(cdn.final_url, tmp, referer, fixed, {}, False)),
                ("aria2c do projeto | direto na URL do CDN (via curl)",
                 aria2_cmd(cdn.final_url, tmp, referer, fixed, {}, True)),
            ]
        else:
            print(f"Sem redirect para CDN (curl: HTTP {cdn.status or 'sem resposta'}).\n")
        if args.browser_ua:
            aria_cases += [
                ("aria2c do projeto | UA do navegador | com cookies",
                 aria2_cmd(url, tmp, referer, args.browser_ua, cookies, True)),
                ("aria2c do projeto | UA do navegador | sem cookies",
                 aria2_cmd(url, tmp, referer, args.browser_ua, {}, True)),
            ]
        for label, cmd in aria_cases:
            for leftover in Path(tmp).glob("diag.bin*"):
                leftover.unlink()
            results.append((label, await aria2_case(cmd)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    width = max(len(label) for label, _ in results)
    print("RESULTADOS")
    for label, outcome in results:
        print(f"  {label.ljust(width)}  ->  {outcome}")


if __name__ == "__main__":
    asyncio.run(main())
