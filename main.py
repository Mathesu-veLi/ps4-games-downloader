import asyncio
import sys
import argparse
from pathlib import Path

import config
import catalog
import llm_parser
import resolver
import downloader
import extractor
import ps4_installer


async def run_cli(query: str):
    print(f"\n========================================================")
    print(f"🎮 PS4 Games Downloader (Modo CLI) - Busca: {query}")
    print(f"========================================================\n")

    print(f"🔍 1. Pesquisando no catálogo ({config.SITE_BASE_URL})...")
    results = await catalog.search_games(query, limit=3)
    if not results:
        print(f"❌ Nenhum resultado encontrado para '{query}'.")
        return

    print(f"✅ {len(results)} candidatos encontrados:")
    for r in results:
        print(f"   • {r['title']} ({r['url']})")

    print(f"\n📄 2. Obtendo conteúdo das páginas em paralelo...")
    candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])

    print(f"\n🧠 3. Comparando edições, suporte a idiomas e patches com a LLM...")
    parsed = llm_parser.parse_game_candidates(candidate_pages, query)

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

    safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
    game_dir = config.DOWNLOAD_DIR / safe_title
    game_dir.mkdir(parents=True, exist_ok=True)
    print(f"📁 Pasta de destino no HDD: {game_dir}")

    all_pkgs = []

    for name, raw_url in download_queue:
        print(f"\n🔗 Resolvendo link do {name} via Zen Browser (Kitsune)...")
        print(f"   URL original: {raw_url}")
        direct_url = await resolver.resolve_download_url(raw_url)
        print(f"   URL direta: {direct_url[:90]}...")

        print(f"\n⬇️ Baixando {name} com aria2c...")
        downloaded_file = await downloader.download_file(
            url=direct_url,
            output_dir=game_dir
        )
        print(f"✅ Arquivo baixado: {downloaded_file}")

        print(f"\n📦 Processando / Descompactando {downloaded_file.name}...")
        pkgs = await extractor.extract_and_cleanup(downloaded_file, parsed.archive_password)
        all_pkgs.extend(pkgs)
        for p in pkgs:
            print(f"   PKG pronto: {p.name}")

    print(f"\n🕹️ Verificando status do PS4 ({config.PS4_IP})...")
    if not ps4_installer.is_ps4_online():
        print(f"⚠️ O PS4 está offline ou inacessível. Os PKGs estão prontos na pasta {game_dir}.")
        return

    print("🚀 Iniciando instalação no PS4 via DirectPackageInstaller...")
    for pkg in all_pkgs:
        print(f"   Enviando {pkg.name}...")
        await ps4_installer.send_pkg_to_ps4(pkg)

    print("\n🎉 Processo concluído com sucesso!")


def main():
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
