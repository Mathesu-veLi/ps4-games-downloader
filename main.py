import argparse
import asyncio
import logging
from pathlib import Path

import config
import catalog
import llm_parser
import resolver
import downloader
from downloader import _safe_filename
import extractor
import fichier_downloader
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

            # Links 1fichier usam o engine do 1fichier-dl (resolve + download em um passo,
            # sem depender do navegador Kitsune/Zen)
            use_fichier_engine = "1fichier" in raw_url.lower() and config.FICHIER_DL_USE_ENGINE

            try:
                if use_fichier_engine:
                    print(f"\n📥 Baixando {name} com o engine 1fichier-dl...")
                    print(f"   URL original: {raw_url}")
                    downloaded_file = await fichier_downloader.download_1fichier_file(
                        url=raw_url,
                        output_dir=game_dir,
                        # A senha do .env tem prioridade; senão usa a senha que o LLM
                        # escolheu para esta versão do jogo (archive_password).
                        password=config.FICHIER_DL_PASSWORD or parsed.archive_password or None,
                        proxy=config.FICHIER_DL_PROXY or None,
                        timeout=config.FICHIER_DL_TIMEOUT,
                        overwrite=config.FICHIER_DL_OVERWRITE,
                    )
                    glog.log(f"Download 1fichier-dl concluído: {downloaded_file}", section="download")
                    print(f"✅ Arquivo baixado: {downloaded_file}")
                else:
                    print(f"\n🔗 Resolvendo link do {name} via Zen Browser (Kitsune)...")
                    print(f"   URL original: {raw_url}")
                    # Para Akirabox, resolvemos sem target_dir para obter o link
                    # direto + cookies e baixar com aria2c (múltiplas conexões,
                    # mais rápido que o navegador). Para outros servidores, o
                    # target_dir permite download direto pelo navegador quando
                    # necessário.
                    is_akirabox = "akirabox" in raw_url.lower()
                    resolved_list = await resolver.resolve_download_urls(
                        raw_url,
                        target_dir=None if is_akirabox else game_dir,
                        custom_filename=_safe_filename(Path(raw_url).name or "arquivo"),
                    )
                    if not resolved_list:
                        raise RuntimeError("Nenhum link direto resolvido")
                    # Para páginas agregadoras, usa o primeiro link de arquivo.
                    resolved = resolved_list[0]
                    direct_url = resolved.url
                    cookies = resolved.cookies
                    glog.log(f"URL direta resolvida: {direct_url}", section="download")
                    print(f"   URL direta: {direct_url[:90]}...")
                    if cookies:
                        print(f"   Cookies de sessão: {len(cookies)} extraído(s)")

                    # Se o download já foi feito pelo navegador (não-Akirabox com
                    # target_dir), usa o caminho do arquivo diretamente.
                    if resolved.downloaded_path and resolved.downloaded_path.exists():
                        downloaded_file = resolved.downloaded_path
                        glog.log(f"Download concluído (via navegador): {downloaded_file}", section="download")
                        print(f"✅ Arquivo baixado: {downloaded_file}")
                    else:
                        print(f"\n⬇️ Baixando {name} com aria2c...")
                        # Links do Akirabox são temporários e de uso único;
                        # se o download falhar (link expirado / 404), re-resolvemos
                        # um link novo antes de desistir.
                        max_link_attempts = 2
                        max_retries_per_link = 3
                        downloaded_file = None
                        link_idx = 0
                        while link_idx < max_link_attempts and downloaded_file is None:
                            if link_idx > 0:
                                print(
                                    f"   Re-resolvendo link akirabox "
                                    f"(tentativa {link_idx + 1}/{max_link_attempts})..."
                                )
                                try:
                                    resolved_list = await resolver.resolve_download_urls(
                                        raw_url,
                                        target_dir=None if is_akirabox else game_dir,
                                        custom_filename=_safe_filename(
                                            Path(raw_url).name or "arquivo"
                                        ),
                                    )
                                    if not resolved_list:
                                        raise RuntimeError("Nenhum link direto resolvido")
                                    resolved = resolved_list[0]
                                    direct_url = resolved.url
                                    cookies = resolved.cookies
                                    glog.log(
                                        f"Novo link direto resolvido: {direct_url[:80]}...",
                                        section="download",
                                    )
                                    print(f"   Novo link direto: {direct_url[:90]}...")
                                except Exception as e:
                                    glog.log(
                                        f"Falha ao re-resolver link de {name}: {e}",
                                        section="download", level="WARNING",
                                    )
                                    link_idx += 1
                                    await asyncio.sleep(3)
                                    continue

                            try:
                                # Links akirabox expiram rápido; usa max_retries=0
                                # para falhar rápido e permitir re-resolução do link.
                                max_retries_akira = 0 if is_akirabox else 5
                                downloaded_file = await downloader.download_file(
                                    url=direct_url,
                                    output_dir=game_dir,
                                    cookies=cookies,
                                    max_retries=max_retries_akira,
                                )
                                glog.log(f"Download concluído: {downloaded_file}", section="download")
                                print(f"✅ Arquivo baixado: {downloaded_file}")
                            except Exception as e:
                                error_msg = str(e)
                                glog.log(
                                    f"Falha no download de {name} "
                                    f"(link {link_idx + 1}): {error_msg}",
                                    section="download", level="WARNING",
                                )
                                is_connection_error = any(
                                    kw in error_msg.lower()
                                    for kw in (
                                        "código de erro 22", "código 22", "http 404", "link expirado",
                                        "servidor não encontrado", "server not found",
                                        "connection refused", "connection timed out",
                                        "dns", "name or service not known",
                                        "unreachable", "timeout",
                                    )
                                )
                                # Se não for erro de conexão ou já esgotou os links,
                                # levanta a exceção para o bloco externo tratar.
                                if not is_connection_error or link_idx >= max_link_attempts - 1:
                                    raise
                                link_idx += 1
                                await asyncio.sleep(3)

                size_mb = downloaded_file.stat().st_size / (2**20) if downloaded_file.exists() else 0
                glog.log(f"Download concluído: {downloaded_file} ({size_mb:.1f} MB)", section="download")

                print(f"\n📦 Processando / Descompactando {downloaded_file.name}...")
                pkgs = await extractor.extract_and_cleanup(downloaded_file, parsed.archive_password)
                all_pkgs.extend(pkgs)
                glog.log(f"PKGs prontos ({name}): {[p.name for p in pkgs]}", section="extração")
                for p in pkgs:
                    print(f"   PKG pronto: {p.name}")
            except resolver.ResolverHumanCheckError as e:
                glog.log(f"{name}: verificação humana necessária: {e}", section="download", level="ERROR")
                print(f"   ⚠️ {name}: {e}")
                failed_items.append(name)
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
