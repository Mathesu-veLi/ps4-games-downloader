import asyncio
import os
import shutil
import logging
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import config
import catalog
import llm_parser
import resolver
import downloader
import extractor
import ps4_installer

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Fila ou estado de instalações pendentes aguardando o PS4 ligar
pending_installations = {}


def is_user_authorized(user_id: int) -> bool:
    if not config.TELEGRAM_ALLOWED_USERS:
        return True
    return user_id in config.TELEGRAM_ALLOWED_USERS


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ Você não tem autorização para usar este bot.")
        return

    msg = (
        f"👋 Olá, {user.first_name}!\n\n"
        "🎮 **PS4 Game Downloader & Installer Bot**\n\n"
        "Basta me enviar o nome de um jogo de PS4 que você deseja baixar (ex: `Bloodborne`).\n\n"
        "🔍 Eu pesquisarei no catálogo do seu site\n"
        "🧠 Selecionarei a melhor versão com voz/legenda em português e servidor Akirabox\n"
        "🔗 Resolverei o link direto no Zen Browser (Kitsune)\n"
        "⬇️ Baixarei em alta velocidade para o `/mnt/HDD`\n"
        "📦 Extrairei e removerei os arquivos compactados\n"
        "🚀 E instalarei diretamente no seu PS4 via DirectPackageInstaller!\n\n"
        "Comandos disponíveis:\n"
        "/status - Verifica conexão com o PS4, Zen Browser e espaço no HDD\n"
        "/help - Ajuda e instruções"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        return

    # Checa espaço em disco no HDD
    hdd_path = config.DOWNLOAD_DIR
    hdd_path.mkdir(parents=True, exist_ok=True)
    total, used, free = shutil.disk_usage(hdd_path)
    free_gb = free // (2**30)
    total_gb = total // (2**30)

    # Checa PS4
    ps4_online = ps4_installer.is_ps4_online()
    ps4_status = "🟢 Online" if ps4_online else "🔴 Offline"

    msg = (
        "📊 **Status do Sistema:**\n\n"
        f"🕹️ **PS4 ({config.PS4_IP}):** {ps4_status}\n"
        f"💻 **PC Host:** {config.PC_IP}\n"
        f"💾 **Espaço Livre no HDD:** {free_gb} GB de {total_gb} GB\n"
        f"📁 **Pasta de Download:** `{config.DOWNLOAD_DIR}`\n"
        f"🌐 **Site Catálogo:** `{config.SITE_BASE_URL}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def handle_game_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_user_authorized(user.id):
        await update.message.reply_text("⛔ Você não tem autorização para usar este bot.")
        return

    query = update.message.text.strip()
    if not query:
        return

    status_msg = await update.message.reply_text(f"🔍 Pesquisando `{query}` no catálogo...", parse_mode="Markdown")

    try:
        # 1. Pesquisa jogos
        results = await catalog.search_games(query, limit=3)
        if not results:
            await status_msg.edit_text(f"❌ Nenhum jogo encontrado para a busca: `{query}`.", parse_mode="Markdown")
            return

        titles_found = "\n".join(f"• {r['title']}" for r in results)
        await status_msg.edit_text(
            f"🔍 **{len(results)} candidatos encontrados:**\n{titles_found}\n\n🧠 Comparando edições, idiomas e patches com a LLM...",
            parse_mode="Markdown"
        )

        # 2. Obtém conteúdo das páginas candidatas em paralelo
        candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])

        # 3. LLM analisa e compara as páginas para selecionar a melhor versão
        parsed = llm_parser.parse_game_candidates(candidate_pages, query)

        audio_str = ", ".join(parsed.audio_languages) if parsed.audio_languages else "Não especificado"
        sub_str = ", ".join(parsed.subtitle_languages) if parsed.subtitle_languages else "Não especificado"

        summary_text = (
            f"🎮 **Versão Selecionada:** {parsed.title}\n"
            f"🆔 **CUSA:** `{parsed.cusa}` | **Região:** {parsed.region}\n"
            f"🗣️ **Áudio:** {audio_str}\n"
            f"💬 **Legendas:** {sub_str}\n"
            f"📦 **Update:** {parsed.update_title or 'Update Selecionado'}\n"
            f"🎯 **Motivo do Update:** {parsed.reason_for_update_choice or 'Otimizado para o console'}\n"
            f"💡 **Critério de Versão:** {parsed.reason_for_choice}\n"
            f"🔑 **Senha:** `{parsed.archive_password}`\n\n"
            "⏳ Iniciando resolução de links e download..."
        )
        await status_msg.edit_text(summary_text, parse_mode="Markdown")

        # Prepara a lista de itens para baixar: (nome, url)
        download_queue = []
        if parsed.game_base_url:
            download_queue.append(("Jogo Base", parsed.game_base_url))
        if parsed.update_url:
            update_label = parsed.update_title or "Update"
            download_queue.append((update_label, parsed.update_url))
        for idx, dlc_url in enumerate(parsed.dlc_urls, start=1):
            download_queue.append((f"DLC {idx}", dlc_url))

        if not download_queue:
            await status_msg.edit_text("❌ Nenhum link de download pôde ser extraído para esta versão.")
            return

        # Diretório exclusivo para este jogo no HDD
        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        ordered_pkg_files = []

        # 4. Processa cada arquivo da fila
        for item_name, raw_url in download_queue:
            progress_line = f"🔗 Resolvendo link do **{item_name}** via Zen Browser (Kitsune)..."
            await status_msg.edit_text(f"{summary_text}\n\n{progress_line}", parse_mode="Markdown")

            # Resolve link direto
            direct_url = await resolver.resolve_download_url(raw_url)

            # Callback de atualização do progresso no Telegram
            async def on_progress(percent, speed, eta, downloaded, total):
                text = (
                    f"{summary_text}\n\n"
                    f"⬇️ **Baixando {item_name}:**\n"
                    f"📊 Progresso: `{percent}%` ({downloaded} / {total})\n"
                    f"⚡ Velocidade: `{speed}` | ⏳ Restante: `{eta}`"
                )
                try:
                    await status_msg.edit_text(text, parse_mode="Markdown")
                except Exception:
                    pass

            downloaded_path = await downloader.download_file(
                url=direct_url,
                output_dir=game_dir,
                progress_callback=on_progress
            )

            # Extração e limpeza de RARs se necessário
            await status_msg.edit_text(
                f"{summary_text}\n\n📦 Processando/extraindo **{item_name}**...",
                parse_mode="Markdown"
            )
            pkgs = await extractor.extract_and_cleanup(downloaded_path, parsed.archive_password)
            ordered_pkg_files.extend(pkgs)

        # 5. Instalação no PS4
        await status_msg.edit_text(
            f"{summary_text}\n\n✅ Todos os arquivos foram baixados e extraídos!\n🕹️ Verificando conexão com o PS4...",
            parse_mode="Markdown"
        )

        if not ps4_installer.is_ps4_online():
            pending_installations[user.id] = ordered_pkg_files
            keyboard = [[InlineKeyboardButton("🎮 Já liguei o PS4, instalar agora!", callback_data=f"install_{user.id}")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            await status_msg.edit_text(
                f"{summary_text}\n\n"
                f"⚠️ **O PS4 ({config.PS4_IP}) está desligado ou inacessível no momento.**\n\n"
                f"Os arquivos `.pkg` estão salvos e prontos em:\n`{game_dir}`\n\n"
                "Ligue o console e abra o DirectPackageInstaller/RemotePKGInstaller no PS4, depois clique no botão abaixo para prosseguir:",
                parse_mode="Markdown",
                reply_markup=reply_markup
            )
            return

        # Se o PS4 já estiver ligado, inicia o envio
        await run_ps4_installation(status_msg, ordered_pkg_files, parsed.title)

    except Exception as e:
        logger.exception("Erro durante processamento do jogo")
        await status_msg.edit_text(f"❌ Ocorreu um erro: `{str(e)}`", parse_mode="Markdown")


async def run_ps4_installation(status_msg, pkgs: list[Path], game_title: str):
    """Envia todos os PKGs em ordem para o PS4."""
    for idx, pkg in enumerate(pkgs, start=1):
        await status_msg.edit_text(
            f"🚀 **Enviando para o PS4 ({idx}/{len(pkgs)}):**\n`{pkg.name}`\n\nAguarde...",
            parse_mode="Markdown"
        )
        success = await ps4_installer.send_pkg_to_ps4(pkg)
        if not success:
            await status_msg.edit_text(
                f"⚠️ O DirectPackageInstaller retornou um aviso ao enviar `{pkg.name}`. Verifique a tela do PS4.",
                parse_mode="Markdown"
            )
            await asyncio.sleep(2)

    await status_msg.edit_text(
        f"🎉 **Instalação disparada com sucesso!**\n\n"
        f"O jogo **{game_title}** ({len(pkgs)} arquivos) foi transmitido para o PS4.\n"
        f"Acompanhe o término da instalação na tela de downloads do console.",
        parse_mode="Markdown"
    )


async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    if data.startswith("install_"):
        user_id = int(data.split("_")[1])
        pkgs = pending_installations.get(user_id)

        if not pkgs:
            await query.edit_message_text("Nenhuma instalação pendente encontrada.")
            return

        if not ps4_installer.is_ps4_online():
            await query.edit_message_text(
                "❌ O PS4 continua inacessível na rede local. Verifique se o cabo/Wi-Fi está conectado e tente novamente."
            )
            return

        await run_ps4_installation(query.message, pkgs, "Jogo Selecionado")
        pending_installations.pop(user_id, None)


def main():
    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "seu_token_telegram_aqui":
        print("ERRO: TELEGRAM_BOT_TOKEN não está preenchido no seu arquivo .env!")
        print("Edite o arquivo /home/veli/Projects/ps4-games-downloader/.env com suas credenciais.")
        return

    app = ApplicationBuilder().token(config.TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("help", start_command))
    app.add_handler(CallbackQueryHandler(button_callback_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_game_request))

    print("🤖 Bot Telegram iniciado com sucesso! Pressione Ctrl+C para parar.")
    app.run_polling()


if __name__ == "__main__":
    main()
