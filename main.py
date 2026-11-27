import argparse
import asyncio
import logging
import shutil
import sys

import catalog
import config
import extractor
import item_downloader
import llm_parser
import ps4_http_server
import ps4_installer
import resolver
from logger_utils import GameLogger
from pkg_verify import PkgVerificationError

# System dependencies required by the pipeline
_REQUIRED_BINARIES = ["aria2c", "curl", "unrar", "7z"]


def _validate_environment() -> list[str]:
    """Checks if system dependencies and critical paths exist.
    Returns a list of problem messages (empty if everything is OK)."""
    problems: list[str] = []

    for binary in _REQUIRED_BINARIES:
        if shutil.which(binary) is None:
            problems.append(f"  • '{binary}' not found in PATH (install it on the system).")

    dpi = config.DIRECT_PACKAGE_INSTALLER_PATH
    # O DirectPackageInstaller só é obrigatório quando o RPI está desabilitado.
    if not config.PS4_RPI_ENABLED and (dpi is None or not dpi.exists()):
        problems.append(
            f"  • DirectPackageInstaller not found at: {dpi or '(not configured)'}\n"
            f"    (Configure DIRECT_PACKAGE_INSTALLER_PATH in .env, or set PS4_RPI_ENABLED=true)"
        )

    if not config.PS4_IP:
        problems.append("  • PS4_IP not configured in .env")

    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "seu_token_telegram_aqui":
        problems.append("  • TELEGRAM_BOT_TOKEN not configured in .env")

    return problems


def _environment_warnings() -> list[str]:
    """Warnings about missing optional items (does not prevent startup)."""
    warnings: list[str] = []
    if not config.FICHIER_DL_CLI_DIR.is_dir():
        warnings.append(
            f"  • 1fichier-dl-cli clone not found at: {config.FICHIER_DL_CLI_DIR}\n"
            f"    (Optional: only 1fichier downloads become unavailable;\n"
            f"    the path can be adjusted with FICHIER_DL_CLI_DIR in .env)\n"
            f"    git clone https://github.com/Mathesu-veLi/1fichier-dl.git {config.FICHIER_DL_CLI_DIR}"
        )
    return warnings


async def run_cli(query: str):
    with GameLogger(query, user_info="CLI") as glog:
        glog.section("CLI Execution")

        print("\n========================================================")
        print(f"🎮 PS4 Games Downloader (CLI Mode) - Search: {query}")
        print(f"📝 Detailed log: {glog.filepath}")
        print("========================================================\n")

        glog.log(f"Starting CLI execution for '{query}'")

        print("🔍 1. Searching catalog (https://dlpsgame.com)...")
        results = await catalog.search_games(query, limit=3)
        if not results:
            glog.log(f"No results found for '{query}'.")
            print(f"❌ No results found for '{query}'.")
            glog.finish(status="NO RESULTS")
            return

        glog.log_json("Results found", results)
        print(f"✅ {len(results)} candidates found:")
        for r in results:
            print(f"   • {r['title']} ({r['url']})")

        print("\n📄 2. Fetching page content in parallel...")
        glog.section("Loading candidate pages")
        candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])
        for page in candidate_pages:
            glog.log(
                f"Page loaded: {page['title']} ({page['url']}) - "
                f"{len(page.get('raw_html', ''))} HTML characters"
            )

        print("\n🧠 3. Comparing editions, language support and patches with the LLM...")
        glog.section("Analysis and version choice by LLM")
        parsed = llm_parser.parse_game_candidates(candidate_pages, query)
        glog.log_json("Winning version returned by LLM", parsed)

        print("\n--------------------------------------------------------")
        print(f"Title: {parsed.title}")
        print(f"CUSA: {parsed.cusa} | Region: {parsed.region}")
        print(f"Audio in {config.PREFERRED_LANGUAGE}: {'Yes' if parsed.has_preferred_audio else 'No'} ({', '.join(parsed.audio_languages)})")
        print(f"Subtitles in {config.PREFERRED_LANGUAGE}: {'Yes' if parsed.has_preferred_subtitles else 'No'} ({', '.join(parsed.subtitle_languages)})")
        print(f"Selected Update: {parsed.update_title or 'Default'}")
        print(f"Reason for Update: {parsed.reason_for_update_choice or 'Optimized for PS4 Slim'}")
        print(f"Version criterion: {parsed.reason_for_choice}")
        print(f"Archive password: {parsed.archive_password}")
        print("--------------------------------------------------------\n")

        download_queue = []
        if parsed.game_base_url:
            download_queue.append(("Jogo Base", parsed.game_base_url))
        if parsed.update_url:
            update_label = parsed.update_title or "Update"
            download_queue.append((update_label, parsed.update_url))
        for idx, dlc_url in enumerate(parsed.dlc_urls, start=1):
            download_queue.append((f"DLC {idx}", dlc_url))

        if not download_queue:
            glog.log("No download link returned by the LLM.")
            print("❌ No download link could be extracted for this version.")
            glog.finish(status="NO LINKS")
            return

        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        # Akirabox folders contain multiple files; expand before downloading.
        expanded_queue = []
        for name, raw_url in download_queue:
            if "akirabox" in raw_url.lower() and "/folder" in raw_url.lower():
                print(f"\n📂 Expanding Akirabox folder: {raw_url}")
                try:
                    folder_files = await resolver.resolve_akirabox_folder(raw_url)
                except Exception as e:
                    glog.log(f"Failed to expand folder {raw_url}: {e}", section="download", level="WARNING")
                    print(f"   ⚠️ Failed to expand folder: {e}")
                else:
                    for file_idx, file_url in enumerate(folder_files, start=1):
                        expanded_queue.append((f"{name}.{file_idx}", file_url))
            else:
                expanded_queue.append((name, raw_url))
        download_queue = expanded_queue

        glog.section("Link resolution and downloads")
        glog.log_json(
            "Download queue",
            [{"item": name, "url": url} for name, url in download_queue],
        )
        glog.log(f"Destination folder: {game_dir}")
        print(f"📁 Destination folder on HDD: {game_dir}")

        all_pkgs = []
        failed_items = []

        for name, raw_url in download_queue:
            glog.log(f"Processing item: {name}", section="download")
            glog.log(f"Original URL: {raw_url}", section="download")

            try:
                downloaded_file = await item_downloader.download_item(
                    raw_url,
                    game_dir,
                    item_name=name,
                    password=parsed.archive_password,
                    notify=print,
                    fallback_urls=parsed.mirrors_for(raw_url),
                )
                size_mb = downloaded_file.stat().st_size / (2**20) if downloaded_file.exists() else 0
                glog.log(f"Download completed: {downloaded_file} ({size_mb:.1f} MB)", section="download")

                print(f"\n📦 Processing / Extracting {downloaded_file.name}...")
                pkgs = await extractor.extract_and_cleanup(downloaded_file, parsed.archive_password)
                all_pkgs.extend(pkgs)
                glog.log(f"PKGs ready ({name}): {[p.name for p in pkgs]}", section="extraction")
                for p in pkgs:
                    print(f"   PKG ready: {p.name}")
            except Exception as e:
                glog.log_error(f"download:{name}", e)
                print(f"   ❌ Failed in {name}: {e}")
                failed_items.append(name)

        if not all_pkgs:
            glog.log(f"No PKG downloaded. Failures: {failed_items}", section="download", level="ERROR")
            print("\n❌ No PKG could be downloaded.")
            glog.finish(status="DOWNLOAD_FAILED", summary=parsed.title)
            return

        glog.section("Installation on PS4")
        print(f"\n🕹️ Checking PS4 status ({config.PS4_IP})...")
        ps4_online = ps4_installer.is_ps4_online()
        glog.log(f"PS4 online: {ps4_online}")
        if not ps4_online:
            glog.log("PS4 offline; packages ready on HDD.", section="ps4")
            print(f"⚠️ The PS4 is offline or inaccessible. PKGs are ready in folder {game_dir}.")
            glog.finish(status="WAITING_FOR_PS4", summary=parsed.title)
            return

        print("🚀 Starting installation on PS4 via Remote PKG Installer...")
        # Ordena pacotes: jogo base -> update -> DLCs (ordem recomendada para instalação).
        all_pkgs = ps4_installer.sort_pkgs_for_installation(all_pkgs)
        for idx, pkg in enumerate(all_pkgs, start=1):
            size_mb = pkg.stat().st_size / (2**20) if pkg.exists() else 0
            glog.log(f"Sending {idx}/{len(all_pkgs)}: {pkg.name} ({size_mb:.1f} MB)", section="ps4")
            print(f"   Sending {pkg.name}...")

            # Monta a URL HTTP do .pkg (inicia o servidor local se necessário) para
            # poder consultar o PS4 se o pacote já está instalado.
            try:
                pkg_url = ps4_http_server.build_pkg_url(pkg, port=config.RPI_HTTP_PORT)
            except FileNotFoundError as exc:
                glog.log(f".pkg not found: {exc}", section="ps4")
                print(f"\n❌ {exc}\n   Delete the file and download again.")
                return

            # Verifica se o PKG já está instalado no PS4 antes de enviar.
            already = await ps4_installer.is_pkg_installed_on_ps4(pkg, pkg_url)
            if already is True:
                glog.log(f"PKG already installed on PS4, skipping: {pkg.name}", section="ps4")
                print(f"   ⏭️  {pkg.name} já está instalado no PS4, pulando.")
                ps4_http_server.stop_http_server()
                continue
            elif already is None:
                glog.log(f"Could not check PS4 install status for {pkg.name}; proceeding anyway.", section="ps4", level="WARNING")
                print(f"   ⚠️  Não foi possível consultar o PS4; tentando instalar {pkg.name} mesmo assim.")

            try:
                success = await ps4_installer.send_pkg_to_ps4(pkg)
            except PkgVerificationError as exc:
                glog.log(f".pkg verification failed: {exc}", section="ps4")
                print(f"\n❌ {exc}\n   Delete the file and download again.")
                return
            glog.log(f"Send result for {pkg.name}: {'success' if success else 'warning/error'}", section="ps4")

        glog.log(f"All {len(all_pkgs)} PKGs were transmitted to the PS4.", section="ps4")
        print("\n🎉 Process completed successfully!")


def main():
    problems = _validate_environment()
    if problems:
        print("\n❌ Environment is not ready. Resolve the items below before using the bot:\n")
        for p in problems:
            print(p)
        print()
        sys.exit(1)

    warnings = _environment_warnings()
    if warnings:
        print("\n⚠️  Missing optional items:\n")
        for w in warnings:
            print(w)
        print()

    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    )
    # Do not log Telegram API URLs, as they contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    parser = argparse.ArgumentParser(description="PS4 Games Downloader & Installer")
    parser.add_argument("query", nargs="?", help="Game name to download via CLI")
    parser.add_argument("--bot", action="store_true", help="Starts the Telegram bot")

    args = parser.parse_args()

    if args.bot or not args.query:
        import bot
        bot.main()
    else:
        asyncio.run(run_cli(args.query))


if __name__ == "__main__":
    main()
