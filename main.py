import argparse
import asyncio
import logging

import config
import catalog
import llm_parser
import resolver
import extractor
import item_downloader
import ps4_installer
from logger_utils import GameLogger


async def run_cli(query: str):
    with GameLogger(query, user_info="CLI") as glog:
        glog.section("Execução via CLI")

        print(f"\n========================================================")
        print(f"🎮 PS4 Games Downloader (Modo CLI) - Busca: {query}")
        print(f"📝 Log detalhado: {glog.filepath}")
        print(f"========================================================\n")

        glog.log(f"Iniciando execução CLI para '{query}'")

        print(f"🔍 1. Pesquisando no catálogo ({config.SITE_BASE_URL})...")
        results = await catalog.search_games(query, limit=3)
        if not results:
            glog.log(f"Nenhum resultado encontrado para '{query}'.")
            print(f"❌ Nenhum resultado encontrado para '{query}'.")
            glog.finish(status="SEM RESULTADOS")
            return

        glog.log_json("Resultados encontrados", results)
        print(f"✅ {len(results)} candidatos encontrados:")
        for r in results:
            print(f"   • {r['title']} ({r['url']})")

        print(f"\n📄 2. Obtendo conteúdo das páginas em paralelo...")
        glog.section("Carregamento das páginas candidatas")
        candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])
        for page in candidate_pages:
            glog.log(
                f"Página carregada: {page['title']} ({page['url']}) - "
                f"{len(page.get('raw_html', ''))} caracteres de HTML"
            )

        print(f"\n🧠 3. Comparando edições, suporte a idiomas e patches com a LLM...")
        glog.section("Análise e escolha da versão pela LLM")
        parsed = llm_parser.parse_game_candidates(candidate_pages, query)
        glog.log_json("Versão vencedora retornada pela LLM", parsed)

        print("\n--------------------------------------------------------")
        print(f"Título: {parsed.title}")
        print(f"CUSA: {parsed.cusa} | Região: {parsed.region}")
        print(f"Áudio PT: {'Sim' if parsed.has_portuguese_audio else 'Não'} ({', '.join(parsed.audio_languages)})")
        print(f"Legendas PT: {'Sim' if parsed.has_portuguese_subtitles else 'Não'} ({', '.join(parsed.subtitle_languages)})")
        print(f"Update Selecionado: {parsed.update_title or 'Padrão'}")
        print(f"Motivo do Update: {parsed.reason_for_update_choice or 'Otimizado para PS4 Slim'}")
        print(f"Critério da versão: {parsed.reason_for_choice}")
        print(f"Senha dos arquivos: {parsed.archive_password}")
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
            glog.log("Nenhum link de download retornado pela LLM.")
            print("❌ Nenhum link de download pôde ser extraído para esta versão.")
            glog.finish(status="SEM LINKS")
            return

        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        # Pastas do Akirabox têm vários arquivos; expande antes de baixar.
        expanded_queue = []
        for name, raw_url in download_queue:
            if "akirabox" in raw_url.lower() and "/folder" in raw_url.lower():
                print(f"\n📂 Expandindo pasta Akirabox: {raw_url}")
                try:
                    folder_files = await resolver.resolve_akirabox_folder(raw_url)
                except Exception as e:
                    glog.log(f"Falha ao expandir pasta {raw_url}: {e}", section="download", level="WARNING")
                    print(f"   ⚠️ Falha ao expandir pasta: {e}")
                else:
                    for file_idx, file_url in enumerate(folder_files, start=1):
                        expanded_queue.append((f"{name}.{file_idx}", file_url))
            else:
                expanded_queue.append((name, raw_url))
        download_queue = expanded_queue

        glog.section("Resolução de links e downloads")
        glog.log_json(
            "Fila de downloads",
            [{"item": name, "url": url} for name, url in download_queue],
        )
        glog.log(f"Pasta de destino: {game_dir}")
        print(f"📁 Pasta de destino no HDD: {game_dir}")

        all_pkgs = []
        failed_items = []

        for name, raw_url in download_queue:
            glog.log(f"Processando item: {name}", section="download")
            glog.log(f"URL original: {raw_url}", section="download")

            try:
                downloaded_file = await item_downloader.download_item(
                    raw_url,
                    game_dir,
                    item_name=name,
                    password=parsed.archive_password,
                    notify=print,
                )
                size_mb = downloaded_file.stat().st_size / (2**20) if downloaded_file.exists() else 0
                glog.log(f"Download concluído: {downloaded_file} ({size_mb:.1f} MB)", section="download")

                print(f"\n📦 Processando / Descompactando {downloaded_file.name}...")
                pkgs = await extractor.extract_and_cleanup(downloaded_file, parsed.archive_password)
                all_pkgs.extend(pkgs)
                glog.log(f"PKGs prontos ({name}): {[p.name for p in pkgs]}", section="extração")
                for p in pkgs:
                    print(f"   PKG pronto: {p.name}")
            except Exception as e:
                glog.log_error(f"download:{name}", e)
                print(f"   ❌ Falha em {name}: {e}")
                failed_items.append(name)

        if not all_pkgs:
            glog.log(f"Nenhum PKG baixado. Falhas: {failed_items}", section="download", level="ERROR")
            print("\n❌ Nenhum PKG pôde ser baixado.")
            glog.finish(status="FALHOU_DOWNLOAD", summary=parsed.title)
            return

        glog.section("Instalação no PS4")
        print(f"\n🕹️ Verificando status do PS4 ({config.PS4_IP})...")
        ps4_online = ps4_installer.is_ps4_online()
        glog.log(f"PS4 online: {ps4_online}")
        if not ps4_online:
            glog.log("PS4 offline; pacotes prontos no HDD.", section="ps4")
            print(f"⚠️ O PS4 está offline ou inacessível. Os PKGs estão prontos na pasta {game_dir}.")
            glog.finish(status="AGUARDANDO PS4", summary=parsed.title)
            return

        print("🚀 Iniciando instalação no PS4 via DirectPackageInstaller...")
        for idx, pkg in enumerate(all_pkgs, start=1):
            size_mb = pkg.stat().st_size / (2**20) if pkg.exists() else 0
            glog.log(f"Enviando {idx}/{len(all_pkgs)}: {pkg.name} ({size_mb:.1f} MB)", section="ps4")
            print(f"   Enviando {pkg.name}...")
            success = await ps4_installer.send_pkg_to_ps4(pkg)
            glog.log(f"Resultado do envio de {pkg.name}: {'sucesso' if success else 'aviso/erro'}", section="ps4")

        glog.log(f"Todos os {len(all_pkgs)} PKGs foram transmitidos para o PS4.", section="ps4")
        print("\n🎉 Processo concluído com sucesso!")


def main():
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    )
    # Não registre URLs da API do Telegram, pois elas contêm o token do bot.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    parser = argparse.ArgumentParser(description="PS4 Games Downloader & Installer")
    parser.add_argument("query", nargs="?", help="Nome do jogo para baixar via CLI")
    parser.add_argument("--bot", action="store_true", help="Inicia o bot do Telegram")

    args = parser.parse_args()

    if args.bot or not args.query:
        import bot
        bot.main()
    else:
        asyncio.run(run_cli(args.query))


if __name__ == "__main__":
    main()
