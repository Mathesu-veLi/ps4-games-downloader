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
from logger_utils import GameLogger

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
# O httpx registra as URLs completas da API do Telegram, incluindo o token do bot.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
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

    user_info = f"{user.full_name} (ID: {user.id}"
    if user.username:
        user_info += f", @{user.username}"
    user_info += ")"

    glog = GameLogger(query, user_info=user_info)
    finish_status = "EM ANDAMENTO"
    finish_summary = None
    status_msg = None

    glog.log(f"Solicitação recebida de {user_info}: '{query}'")

    try:
        status_msg = await update.message.reply_text(
            f"🔍 Pesquisando `{query}` no catálogo...", parse_mode="Markdown"
        )

        # 1. Pesquisa jogos
        glog.section("1. Busca no catálogo")
        results = await catalog.search_games(query, limit=3)
        if not results:
            glog.log(f"Nenhum jogo encontrado para '{query}'.")
            finish_status = "SEM RESULTADOS"
            await status_msg.edit_text(f"❌ Nenhum jogo encontrado para a busca: `{query}`.", parse_mode="Markdown")
            return

        glog.log_json("Resultados encontrados", results)
        titles_found = "\n".join(f"• {r['title']}" for r in results)
        await status_msg.edit_text(
            f"🔍 **{len(results)} candidatos encontrados:**\n{titles_found}\n\n🧠 Comparando edições, idiomas e patches com a LLM...",
            parse_mode="Markdown"
        )

        # 2. Obtém conteúdo das páginas candidatas em paralelo
        glog.section("2. Carregamento das páginas candidatas")
        candidate_pages = await asyncio.gather(*[catalog.get_game_page_content(r["url"]) for r in results])
        for page in candidate_pages:
            glog.log(
                f"Página carregada: {page['title']} ({page['url']}) - "
                f"{len(page.get('raw_html', ''))} caracteres de HTML"
            )

        # 3. LLM analisa e compara as páginas para selecionar a melhor versão
        glog.section("3. Análise e escolha da versão pela LLM")
        parsed = llm_parser.parse_game_candidates(candidate_pages, query)
        glog.log_json("Versão vencedora retornada pela LLM", parsed)
        glog.log(f"Resumo: {parsed.title} ({parsed.cusa} - {parsed.region}) | "
                 f"Update: {parsed.update_title or 'nenhum'}")
        finish_summary = f"{parsed.title} ({parsed.cusa})"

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
            glog.log("A LLM não retornou nenhum link de download para esta versão.")
            finish_status = "SEM LINKS"
            await status_msg.edit_text("❌ Nenhum link de download pôde ser extraído para esta versão.")
            return

        # Diretório exclusivo para este jogo no HDD
        safe_title = "".join(c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")).strip()
        game_dir = config.DOWNLOAD_DIR / safe_title
        game_dir.mkdir(parents=True, exist_ok=True)

        glog.section("4. Resolução de links e downloads")
        glog.log_json(
            "Fila de downloads",
            [{"item": item_name, "url": url} for item_name, url in download_queue],
        )
        glog.log(f"Pasta de destino: {game_dir}")

        ordered_pkg_files = []

        # 4. Processa cada arquivo da fila
        for item_name, raw_url in download_queue:
            glog.log(f"Processando item: {item_name}", section="download")
            glog.log(f"URL original: {raw_url}", section="download")

            progress_line = f"🔗 Resolvendo link do **{item_name}** via Zen Browser (Kitsune)..."
            await status_msg.edit_text(f"{summary_text}\n\n{progress_line}", parse_mode="Markdown")

            # Resolve link direto
            direct_url = await resolver.resolve_download_url(raw_url)
            glog.log(f"URL direta resolvida: {direct_url}", section="download")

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
            size_mb = downloaded_path.stat().st_size / (2**20) if downloaded_path.exists() else 0
            glog.log(f"Download concluído: {downloaded_path} ({size_mb:.1f} MB)", section="download")

            # Extração e limpeza de RARs se necessário
            await status_msg.edit_text(
                f"{summary_text}\n\n📦 Processando/extraindo **{item_name}**...",
                parse_mode="Markdown"
            )
            pkgs = await extractor.extract_and_cleanup(downloaded_path, parsed.archive_password)
            ordered_pkg_files.extend(pkgs)
            glog.log(f"PKGs prontos ({item_name}): {[p.name for p in pkgs]}", section="extração")

        # 5. Instalação no PS4
        glog.section("5. Instalação no PS4")
        await status_msg.edit_text(
            f"{summary_text}\n\n✅ Todos os arquivos foram baixados e extraídos!\n🕹️ Verificando conexão com o PS4...",
            parse_mode="Markdown"
        )

        ps4_online = ps4_installer.is_ps4_online()
        glog.log(f"PS4 online: {ps4_online}")

        if not ps4_online:
            glog.log("PS4 offline. Instalação pendente; pacotes prontos no HDD.", section="ps4")
            pending_installations[user.id] = {
                "pkgs": ordered_pkg_files,
                "game_title": parsed.title,
                "log_path": str(glog.filepath),
            }
            keyboard = [[InlineKeyboardButton("🎮 Já liguei o PS4, instalar agora!", callback_data=f"install_{user.id}")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            finish_status = "AGUARDANDO PS4"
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
        await run_ps4_installation(status_msg, ordered_pkg_files, parsed.title, glog=glog)
        finish_status = "INSTALAÇÃO DISPARADA"

    except Exception as e:
        finish_status = "FALHOU"
        glog.log_error("bot", e)
        logger.exception("Erro durante processamento do jogo")
        if status_msg:
            await status_msg.edit_text(f"❌ Ocorreu um erro: `{str(e)}`", parse_mode="Markdown")

    finally:
        glog.finish(status=finish_status, summary=finish_summary)


async def run_ps4_installation(
    status_msg,
    pkgs: list[Path],
    game_title: str,
    glog: GameLogger | None = None,
):
    """Envia todos os PKGs em ordem para o PS4."""
    if glog:
        glog.section(f"Envio dos PKGs para o PS4: {game_title}")
        glog.log_json("Arquivos que serão enviados", [str(p) for p in pkgs], section="ps4")

    for idx, pkg in enumerate(pkgs, start=1):
        if glog:
            size_mb = pkg.stat().st_size / (2**20) if pkg.exists() else 0
            glog.log(f"Enviando {idx}/{len(pkgs)}: {pkg.name} ({size_mb:.1f} MB)", section="ps4")

        await status_msg.edit_text(
            f"🚀 **Enviando para o PS4 ({idx}/{len(pkgs)}):**\n`{pkg.name}`\n\nAguarde...",
            parse_mode="Markdown"
        )
        success = await ps4_installer.send_pkg_to_ps4(pkg)
        if glog:
            glog.log(f"Resultado do envio de {pkg.name}: {'sucesso' if success else 'aviso/erro'}", section="ps4")
        if not success:
            await status_msg.edit_text(
                f"⚠️ O DirectPackageInstaller retornou um aviso ao enviar `{pkg.name}`. Verifique a tela do PS4.",
                parse_mode="Markdown"
            )
            await asyncio.sleep(2)

    if glog:
        glog.log(f"Todos os {len(pkgs)} PKGs foram transmitidos para o PS4.", section="ps4")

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
        pending = pending_installations.get(user_id)

        if not pending:
            await query.edit_message_text("Nenhuma instalação pendente encontrada.")
            return

        if isinstance(pending, dict):
            pkgs = pending.get("pkgs") or []
            game_title = pending.get("game_title") or "Jogo Selecionado"
            log_path = pending.get("log_path")
        else:
            # Compatibilidade com instalações pendentes no formato antigo (lista).
            pkgs = pending
            game_title = "Jogo Selecionado"
            log_path = None

        if not pkgs:
            await query.edit_message_text("Nenhuma instalação pendente encontrada.")
            return

        user = query.from_user
        user_info = f"{user.full_name} (ID: {user.id})" if user else "Telegram"
        glog = (
            GameLogger.resume(log_path, user_info=user_info)
            if log_path
            else GameLogger(f"instalacao-{game_title}", user_info=user_info)
        )
        finish_status = "FALHOU"

        try:
            glog.log(f"Botão de instalação acionado por {user_info}.", section="callback")
            if not ps4_installer.is_ps4_online():
                glog.log("PS4 continua inacessível; instalação não iniciada.", section="callback")
                finish_status = "PS4 OFFLINE"
                await query.edit_message_text(
                    "❌ O PS4 continua inacessível na rede local. Verifique se o cabo/Wi-Fi está conectado e tente novamente."
                )
                return

            await run_ps4_installation(query.message, pkgs, game_title, glog=glog)
            pending_installations.pop(user_id, None)
            finish_status = "INSTALAÇÃO DISPARADA"
        except Exception as e:
            glog.log_error("callback-install", e)
            raise
        finally:
            glog.finish(status=finish_status, summary=game_title)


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
