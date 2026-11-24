#!/usr/bin/env python3
"""Diagnoses what the server responds to each client/header combination.

Resolves an Akirabox link (or uses --direct-url) and tests, only until the first response,
tool variations (curl/aria2c), User-Agent, cookies and Accept. No large file
is downloaded: curl aborts upon receiving headers and aria2c is interrupted
after a few seconds. Tokens and cookie values are not printed.

Usage:
    python scripts/akirabox_diagnostics.py "<Akirabox page URL>" \\
        --browser-ua "<navigator.userAgent from Zen>"
    python scripts/akirabox_diagnostics.py --direct-url "<direct link>" [--cookie name=value]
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
ARIA2_SECONDS = 8  # if aria2c keeps running after this, the server accepted it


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
    return f"HTTP {match.group(1)}" if match else f"no response (curl exited with {code})"


async def aria2_case(cmd: list[str]) -> str:
    """Runs aria2c for a few seconds; if it keeps running, the server accepted it."""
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
        return "accepted (download started; interrupted by diagnosis)" + extra
    await process.wait()
    status = downloader.STATUS_REGEX.search("\n".join(lines))
    if status:
        return f"HTTP {status.group(1)} (aria2c exited with code {process.returncode})"
    return "completed" if process.returncode == 0 else f"failed without HTTP status (code {process.returncode})"


def aria2_cmd(url, tmp, referer, ua, cookies, browser_like: bool) -> list[str]:
    if browser_like:  # exactly what the project downloader sends today
        cmd = downloader._build_aria2c_cmd(url, Path(tmp), "diag.bin", 8, 8, referer, cookies)
        cmd = [f"--user-agent={ua}" if a.startswith("--user-agent=") else a for a in cmd]
        return cmd[:-1] + ["--max-tries=1", "--timeout=20", "--summary-interval=1", cmd[-1]]
    cmd = [  # stock aria2c: metalink Accept + Want-Digest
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
    parser.add_argument("page_url", nargs="?", help="URL of the Akirabox page (resolved in browser)")
    parser.add_argument("--direct-url", help="use this direct link instead of resolving the page")
    parser.add_argument("--cookie", action="append", default=[], metavar="NAME=VALUE",
                        help="extra cookie for --direct-url mode (repeatable)")
    parser.add_argument("--browser-ua", help="Real browser User-Agent (navigator.userAgent)")
    args = parser.parse_args()
    if not args.page_url and not args.direct_url:
        parser.error("provide the page URL or --direct-url")
    for tool in ("curl", "aria2c"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found in PATH")

    if args.direct_url:
        url = args.direct_url
        cookies = dict(c.split("=", 1) for c in args.cookie if "=" in c)
    else:
        import resolver  # only here: requires browser automation
        resolved = (await resolver.resolve_download_urls(args.page_url, target_dir=None, custom_filename="file"))[0]
        url, cookies = resolved.url, dict(resolved.cookies or {})

    referer = downloader._referer_for(url)
    print(f"Link: {downloader.mask_url(url)}")
    print(f"Cookies received from browser: {', '.join(cookies) or 'none'}")
    print(f"Project User-Agent: {downloader.USER_AGENT}")
    print(f"Browser User-Agent: {args.browser_ua or '(not provided)'}\n")

    fixed = downloader.USER_AGENT
    cases = [
        ("curl | project UA | with cookies", curl_case(url, referer, fixed, cookies, "*/*")),
        ("curl | project UA | without cookies", curl_case(url, referer, fixed, {}, "*/*")),
        ("curl | project UA | metalink Accept", curl_case(url, referer, fixed, cookies, ARIA2_ACCEPT)),
    ]
    if args.browser_ua:
        cases += [
            ("curl | browser UA | with cookies", curl_case(url, referer, args.browser_ua, cookies, "*/*")),
            ("curl | browser UA | without cookies", curl_case(url, referer, args.browser_ua, {}, "*/*")),
        ]
    results = []
    for label, coro in cases:
        results.append((label, await coro))

    tmp = tempfile.mkdtemp(prefix="diag-akirabox-")
    try:
        aria_cases = [
            ("stock aria2c | project UA | with cookies", aria2_cmd(url, tmp, referer, fixed, cookies, False)),
            ("project aria2c (browser headers) | project UA | with cookies",
             aria2_cmd(url, tmp, referer, fixed, cookies, True)),
            ("project aria2c | project UA | without cookies", aria2_cmd(url, tmp, referer, fixed, {}, True)),
        ]
        # The Akirabox gateway redirects to a signed CDN URL: curl obtains that URL
        # and aria2c is tested directly on it, as the project downloader does.
        cdn = await downloader._probe_with_curl(url, referer, cookies)
        if cdn.ok and cdn.final_url != url:
            print(f"Final CDN URL (via curl): {downloader.mask_url(cdn.final_url)}\n")
            aria_cases += [
                ("stock aria2c | direct on CDN URL (via curl)",
                 aria2_cmd(cdn.final_url, tmp, referer, fixed, {}, False)),
                ("project aria2c | direct on CDN URL (via curl)",
                 aria2_cmd(cdn.final_url, tmp, referer, fixed, {}, True)),
            ]
        else:
            print(f"No redirect to CDN (curl: HTTP {cdn.status or 'no response'}).\n")
        if args.browser_ua:
            aria_cases += [
                ("project aria2c | browser UA | with cookies",
                 aria2_cmd(url, tmp, referer, args.browser_ua, cookies, True)),
                ("project aria2c | browser UA | without cookies",
                 aria2_cmd(url, tmp, referer, args.browser_ua, {}, True)),
            ]
        for label, cmd in aria_cases:
            for leftover in Path(tmp).glob("diag.bin*"):
                leftover.unlink()
            results.append((label, await aria2_case(cmd)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    width = max(len(label) for label, _ in results)
    print("RESULTS")
    for label, outcome in results:
        print(f"  {label.ljust(width)}  ->  {outcome}")


if __name__ == "__main__":
    asyncio.run(main())
