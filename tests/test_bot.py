import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402
import config  # noqa: E402
from job_queue import JobQueue  # noqa: E402


def make_update(text="Bloodborne", user_id=1, name="Levi"):
    message = SimpleNamespace(text=text, reply_text=mock.AsyncMock())
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, first_name=name, full_name=name, username=None),
        effective_chat=SimpleNamespace(id=user_id),
        message=message,
    )


def replies(update):
    return [call.args[0] for call in update.message.reply_text.await_args_list]


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target, name, value in (
            (bot, "job_queue", JobQueue()),
            (bot, "active_downloads", {}),
            (config, "TELEGRAM_ALLOWED_USERS", []),
            (config, "MIN_FREE_SPACE_GB", 60),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(config, "DOWNLOAD_DIR", Path(tmp.name) / "downloads")
        patcher.start()
        self.addCleanup(patcher.stop)


class AuthorizationTest(BotTestCase):
    async def test_lista_vazia_libera_todos(self):
        self.assertTrue(bot.is_user_authorized(123))

    async def test_lista_preenchida_restringe(self):
        with mock.patch.object(config, "TELEGRAM_ALLOWED_USERS", [1, 2]):
            self.assertTrue(bot.is_user_authorized(1))
            self.assertFalse(bot.is_user_authorized(3))

    async def test_usuario_nao_autorizado_nao_entra_na_fila(self):
        update = make_update(user_id=9)
        with mock.patch.object(config, "TELEGRAM_ALLOWED_USERS", [1]):
            await bot.handle_game_request(update, mock.Mock())
        self.assertIn("You are not authorized", replies(update)[0])
        self.assertEqual(bot.job_queue.jobs(), [])


class CommandsTest(BotTestCase):
    async def test_todos_os_comandos_tem_descricao_e_estao_na_ajuda(self):
        names = [c.command for c in bot.BOT_COMMANDS]
        self.assertEqual(len(names), len(set(names)))
        for command in bot.BOT_COMMANDS:
            self.assertTrue(command.description)
            self.assertIn(f"/{command.command} - {command.description}", bot.commands_help())
        for expected in ("start", "help", "status", "queue", "cancel", "space", "ps4"):
            self.assertIn(expected, names)

    async def test_post_init_registra_os_comandos_no_telegram(self):
        app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=mock.AsyncMock()))
        await bot.post_init(app)
        app.bot.set_my_commands.assert_awaited_once_with(bot.BOT_COMMANDS)

    async def test_post_init_nao_quebra_se_o_telegram_falhar(self):
        app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=mock.AsyncMock(side_effect=RuntimeError("rede"))))
        await bot.post_init(app)  # should not raise

    async def test_fila_vazia(self):
        update = make_update()
        await bot.queue_command(update, mock.Mock())
        self.assertIn("The queue is empty", replies(update)[0])

    async def test_fila_mostra_andamento_e_espera(self):
        running = bot.job_queue.add(1, "Bloodborne")
        await bot.job_queue.acquire(running)
        bot.job_queue.add(2, "Spider-Man")
        update = make_update(user_id=1)
        await bot.queue_command(update, mock.Mock())
        text = replies(update)[0]
        self.assertIn("▶️ Bloodborne (yours) — in progress", text)
        self.assertIn("1. Spider-Man", text)
        bot.job_queue.release(running)

    async def test_cancelar_sem_pedidos(self):
        update = make_update()
        await bot.cancel_command(update, mock.Mock())
        self.assertIn("You have no requests", replies(update)[0])

    async def test_cancelar_interrompe_o_download_em_andamento(self):
        job = bot.job_queue.add(1, "Bloodborne")
        await bot.job_queue.acquire(job)
        event = asyncio.Event()
        bot.active_downloads[1] = event
        update = make_update(user_id=1)
        await bot.cancel_command(update, mock.Mock())
        self.assertTrue(event.is_set())
        self.assertTrue(job.cancelled)
        self.assertIn("interrupted", replies(update)[0])
        bot.job_queue.release(job)

    async def test_espaco_mostra_livre_e_minimo(self):
        update = make_update()
        await bot.space_command(update, mock.Mock())
        text = replies(update)[0]
        self.assertIn("Disk space", text)
        self.assertIn("60 GB", text)

    async def test_ps4_offline_e_online(self):
        for online, expected in ((True, "Online"), (False, "Offline")):
            update = make_update()
            with mock.patch.object(config, "PS4_IP", "10.0.0.5"), \
                    mock.patch.object(bot.ps4_installer, "is_ps4_online", return_value=online):
                await bot.ps4_command(update, mock.Mock())
            self.assertIn(expected, replies(update)[0])


class FreeSpaceTest(BotTestCase):
    async def test_cria_a_pasta_e_devolve_gb_inteiros(self):
        usage = SimpleNamespace(free=75 * 2**30 + 123, total=100 * 2**30, used=0)
        with mock.patch("shutil.disk_usage", return_value=usage):
            self.assertEqual(bot.free_space_gb(config.DOWNLOAD_DIR), 75)
        self.assertTrue(config.DOWNLOAD_DIR.is_dir())

    async def test_mensagem_cita_o_livre_e_o_minimo(self):
        message = bot.low_space_message(12)
        self.assertIn("12 GB", message)
        self.assertIn("60 GB", message)


class HandleGameRequestTest(BotTestCase):
    async def test_sem_espaco_nao_enfileira(self):
        update = make_update()
        process = mock.AsyncMock()
        with mock.patch.object(bot, "free_space_gb", return_value=10), \
                mock.patch.object(bot, "_process_game_request", process):
            await bot.handle_game_request(update, mock.Mock())
        self.assertIn("Insufficient space", replies(update)[0])
        process.assert_not_called()
        self.assertEqual(bot.job_queue.jobs(), [])

    async def test_pedido_normal_e_processado_e_sai_da_fila(self):
        update = make_update(text="  Bloodborne  ")
        process = mock.AsyncMock()
        with mock.patch.object(bot, "free_space_gb", return_value=500), \
                mock.patch.object(bot, "_process_game_request", process):
            await bot.handle_game_request(update, mock.Mock())
        process.assert_awaited_once()
        self.assertEqual(process.await_args.args[2].query, "Bloodborne")
        self.assertEqual(bot.job_queue.jobs(), [])
        self.assertEqual(replies(update), [])  # no wait, no queue notice

    async def test_mensagem_vazia_e_ignorada(self):
        update = make_update(text="   ")
        process = mock.AsyncMock()
        with mock.patch.object(bot, "_process_game_request", process):
            await bot.handle_game_request(update, mock.Mock())
        process.assert_not_called()

    async def test_segundo_pedido_espera_o_primeiro(self):
        first, second = make_update("A", user_id=1), make_update("B", user_id=2)
        gate = asyncio.Event()
        order: list[str] = []

        async def process(update, context, job):
            order.append(f"inicio {job.query}")
            if job.query == "A":
                await gate.wait()
            order.append(f"fim {job.query}")

        with mock.patch.object(bot, "free_space_gb", return_value=500), \
                mock.patch.object(bot, "_process_game_request", process):
            task_a = asyncio.create_task(bot.handle_game_request(first, mock.Mock()))
            await asyncio.sleep(0)
            task_b = asyncio.create_task(bot.handle_game_request(second, mock.Mock()))
            await asyncio.sleep(0.01)
            self.assertIn("position 1", replies(second)[0])
            self.assertEqual(order, ["inicio A"])
            gate.set()
            await asyncio.gather(task_a, task_b)
        self.assertEqual(order, ["inicio A", "fim A", "inicio B", "fim B"])

    async def test_pedido_cancelado_na_espera_e_removido(self):
        first, second = make_update("A", user_id=1), make_update("B", user_id=2)
        gate = asyncio.Event()

        async def process(*args):
            await gate.wait()

        process = mock.AsyncMock(side_effect=process)
        with mock.patch.object(bot, "free_space_gb", return_value=500), \
                mock.patch.object(bot, "_process_game_request", process):
            task_a = asyncio.create_task(bot.handle_game_request(first, mock.Mock()))
            await asyncio.sleep(0)
            task_b = asyncio.create_task(bot.handle_game_request(second, mock.Mock()))
            await asyncio.sleep(0.01)
            await bot.cancel_command(make_update(user_id=2), mock.Mock())
            await asyncio.wait_for(task_b, timeout=1)
            gate.set()
            await task_a
        self.assertIn("removed from the queue", replies(second)[-1])
        self.assertEqual(process.await_count, 1)  # only request A was processed


class NotifyTest(BotTestCase):
    async def test_envia_mensagem_nova(self):
        context = SimpleNamespace(bot=SimpleNamespace(send_message=mock.AsyncMock()))
        await bot.notify(context, 42, "pronto")
        context.bot.send_message.assert_awaited_once_with(chat_id=42, text="pronto", parse_mode="Markdown")

    async def test_falha_no_envio_nao_propaga(self):
        context = SimpleNamespace(bot=SimpleNamespace(send_message=mock.AsyncMock(side_effect=RuntimeError("x"))))
        await bot.notify(context, 42, "pronto")  # should not raise


class MainSetupTest(unittest.TestCase):
    def build_app(self):
        with mock.patch.object(config, "TELEGRAM_BOT_TOKEN", "123456:ABC-DEF"), \
                mock.patch("telegram.ext.Application.run_polling", autospec=True) as polling:
            bot.main()
        polling.assert_called_once()
        return polling.call_args.args[0]  # the Application that received run_polling()

    def test_registra_um_handler_para_cada_comando_do_menu(self):
        app = self.build_app()
        registered = {
            command
            for handler in app.handlers[0]
            if hasattr(handler, "commands")
            for command in handler.commands
        }
        for command in bot.BOT_COMMANDS:
            self.assertIn(command.command, registered)

    def test_processa_updates_em_paralelo(self):
        # without this /queue, /cancel and the cancel button wait for the download to finish
        self.assertGreater(self.build_app().concurrent_updates, 1)

    def test_sem_token_nao_inicia(self):
        with mock.patch.object(config, "TELEGRAM_BOT_TOKEN", ""), \
                mock.patch("builtins.print"), \
                mock.patch("telegram.ext.Application.run_polling") as polling:
            bot.main()
        polling.assert_not_called()


if __name__ == "__main__":
    unittest.main()
