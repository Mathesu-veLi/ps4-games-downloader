"""Downloader tests against a local HTTP server (requires aria2c and curl)."""
import asyncio
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import downloader  # noqa: E402

SIZE = 8 * 1024 * 1024
DATA = b"0123456789abcdef" * (SIZE // 16)


class FakeHost:
    """Local server. `rule(handler, ranged)` returns a status to refuse, or None."""

    def __init__(self, rule=None, redirect=False, delay=0.0, signed=False):
        self.rule, self.redirect, self.delay, self.signed = rule, redirect, delay, signed
        self.requests: list[tuple[str, str | None]] = []
        host = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, code, **headers):
                self.send_response(code)
                for key, value in headers.items():
                    self.send_header(key.replace("_", "-"), value)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                rng = self.headers.get("Range")
                host.requests.append((self.path.split("?")[0], rng))
                if self.path.startswith("/download/"):
                    refused = host.rule(self) if host.rule else None
                    if refused:
                        return self.reply(refused)
                    if host.redirect:
                        # com signed=True, o gateway emite uma URL "ruim" para quem se parece com o aria2c
                        sig = "bad" if host.signed and "blocked" in self.headers.get("User-Agent", "") else "ok"
                        return self.reply(302, Location=f"http://127.0.0.1:{host.port}/cdn/f.pkg?sig={sig}")
                if self.path.startswith("/cdn/") and "sig=bad" in self.path:
                    return self.reply(403)
                first, last = 0, SIZE - 1
                if rng:
                    start, _, end = rng[6:].partition("-")
                    first, last = int(start), int(end) if end else SIZE - 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {first}-{last}/{SIZE}")
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(last - first + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                try:
                    for pos in range(first, last + 1, 262144):
                        self.wfile.write(DATA[pos:min(pos + 262144, last + 1)])
                        if host.delay:
                            time.sleep(host.delay)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/download/token/f.pkg"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def ranged(self, prefix):
        return [r for r in self.requests if r[0].startswith(prefix) and r[1]]


def blocks_aria2c(*args, **kwargs):
    """Simulates a gateway that recognizes aria2c (curl uses another User-Agent)."""
    return [a.replace(downloader.USER_AGENT, "aria2-blocked") for a in _original_cmd(*args, **kwargs)]


_original_cmd = downloader._build_aria2c_cmd


@unittest.skipUnless(shutil.which("aria2c") and shutil.which("curl"), "requer aria2c e curl")
class DownloaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(setattr, downloader, "_build_aria2c_cmd", _original_cmd)
        self.addCleanup(setattr, downloader, "_TRANSIENT_BACKOFF", downloader._TRANSIENT_BACKOFF)
        self.addCleanup(setattr, downloader, "_CURL_PROGRESS_INTERVAL", downloader._CURL_PROGRESS_INTERVAL)

    def run_download(self, host):
        return asyncio.run(downloader.download_file(host.url, output_dir=self.dir, retry_delay=0.1))

    def test_aceita_servidor_que_recusa_accept_de_metalink(self):
        def rule(h):
            return 403 if "metalink" in h.headers.get("Accept", "") or h.headers.get("Want-Digest") else None

        with FakeHost(rule) as host:
            path = self.run_download(host)
            self.assertEqual(path.read_bytes(), DATA)
            self.assertGreaterEqual(len(host.ranged("/download/")), 2)  # multiple connections

    def test_gateway_que_recusa_aria2c_usa_cdn_com_varias_conexoes(self):
        downloader._build_aria2c_cmd = blocks_aria2c
        def rule(h):
            return 403 if "blocked" in h.headers.get("User-Agent", "") else None

        with FakeHost(rule, redirect=True) as host:
            path = self.run_download(host)
            self.assertEqual(path.read_bytes(), DATA)
            self.assertGreaterEqual(len(host.ranged("/cdn/")), 2)

    def test_akirabox_pre_resolve_o_redirect_com_curl_antes_do_aria2c(self):
        downloader._build_aria2c_cmd = blocks_aria2c
        downloader._GATEWAY_HOSTS = ("127.0.0.1",)
        self.addCleanup(setattr, downloader, "_GATEWAY_HOSTS", downloader._GATEWAY_HOSTS)
        with FakeHost(redirect=True, signed=True) as host:
            path = self.run_download(host)
            self.assertEqual(path.read_bytes(), DATA)
            # only curl went through the gateway; aria2c went straight to the CDN, no 403 or retry
            self.assertEqual(sum(1 for r in host.requests if r[0].startswith("/download/")), 1)
            self.assertGreaterEqual(len(host.ranged("/cdn/")), 2)

    def test_sem_redirect_cai_para_curl(self):
        downloader._build_aria2c_cmd = blocks_aria2c
        def rule(h):
            return 403 if "blocked" in h.headers.get("User-Agent", "") else None

        with FakeHost(rule) as host:
            path = self.run_download(host)
            self.assertEqual(path.read_bytes(), DATA)

    def test_link_morto_levanta_link_expirado_sem_insistir(self):
        with FakeHost(lambda h: 403) as host:
            with self.assertRaises(downloader.LinkExpiredError) as ctx:
                self.run_download(host)
            self.assertEqual(ctx.exception.http_status, 403)
            self.assertFalse((self.dir / "f.pkg").exists())

    def test_403_em_link_novo_e_expirado_nao_e_morto(self):
        with FakeHost(lambda h: 403) as host:
            with self.assertRaises(downloader.LinkExpiredError) as ctx:
                self.run_download(host)
            self.assertNotIsInstance(ctx.exception, downloader.LinkDeadError)

    def test_404_em_link_novo_levanta_link_morto(self):
        with FakeHost(lambda h: 404) as host:
            with self.assertRaises(downloader.LinkDeadError) as ctx:
                self.run_download(host)
            self.assertEqual(ctx.exception.http_status, 404)
            self.assertIn("no longer exists", str(ctx.exception))

    def test_429_espera_e_repete_o_mesmo_link(self):
        downloader._TRANSIENT_BACKOFF = 0.2
        calls = {"n": 0}

        def rule(handler):
            calls["n"] += 1
            return 429 if calls["n"] == 1 else None

        with FakeHost(rule) as host:
            self.assertEqual(self.run_download(host).read_bytes(), DATA)

    def test_curl_reporta_progresso_com_o_total_da_sonda(self):
        downloader._build_aria2c_cmd = blocks_aria2c
        downloader._CURL_PROGRESS_INTERVAL = 0.3
        calls = []
        def rule(h):
            return 403 if "blocked" in h.headers.get("User-Agent", "") else None

        with FakeHost(rule, delay=0.08) as host:
            path = asyncio.run(downloader.download_file(
                host.url, output_dir=self.dir, retry_delay=0.1,
                progress_callback=lambda *args: calls.append(args)))
        self.assertEqual(path.read_bytes(), DATA)
        self.assertTrue(calls, "o curl deveria ter notificado progresso")
        self.assertEqual(calls[-1][5], "curl")
        self.assertEqual(calls[-1][4], "8.0MiB")  # total veio da sonda

    def test_erro_do_aria2c_traz_o_status_http(self):
        with FakeHost(lambda h: 503) as host:
            downloader._TRANSIENT_BACKOFF = 0.1
            with self.assertRaises(downloader.DownloadError) as ctx:
                asyncio.run(downloader.download_file(host.url, output_dir=self.dir, max_retries=1, retry_delay=0.1))
            self.assertEqual(ctx.exception.http_status, 503)
            self.assertIn("HTTP 503", str(ctx.exception))


class TerminateProcessTests(unittest.TestCase):
    """_terminate_process: SIGTERM first (aria2c saves the .aria2 file), SIGKILL as a last resort."""

    @staticmethod
    async def _spawn(ignore_sigterm: bool):
        code = (
            "import signal, time\n"
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_sigterm else "")
            + "print('pronto', flush=True)\ntime.sleep(60)"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE
        )
        await process.stdout.readline()  # waits for the handler to be installed
        return process

    def test_encerra_com_sigterm(self):
        async def run():
            process = await self._spawn(ignore_sigterm=False)
            await downloader._terminate_process(process, grace=5.0)
            return process.returncode

        self.assertEqual(asyncio.run(run()), -signal.SIGTERM)

    def test_usa_sigkill_quando_ignora_sigterm(self):
        async def run():
            process = await self._spawn(ignore_sigterm=True)
            await downloader._terminate_process(process, grace=0.3)
            return process.returncode

        self.assertEqual(asyncio.run(run()), -signal.SIGKILL)

    def test_processo_ja_encerrado_nao_faz_nada(self):
        async def run():
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
            await process.wait()
            await downloader._terminate_process(process)
            return process.returncode

        self.assertEqual(asyncio.run(run()), 0)


class CancelamentoDaTaskTests(unittest.TestCase):
    """Cancelling the asyncio task (not only cancel_event) must not leave the child process orphaned."""

    def run_cancelled(self, tool: str, **kwargs) -> int:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        bin_dir, pidfile = tmp / "bin", tmp / "pid"
        bin_dir.mkdir()
        fake = bin_dir / tool
        fake.write_text(f'#!/bin/sh\necho $$ > "{pidfile}"\nexec sleep 60\n')
        fake.chmod(0o755)

        async def run() -> int:
            task = asyncio.create_task(
                downloader.download_file("http://127.0.0.1:9/f.pkg", output_dir=tmp / "dl", **kwargs)
            )
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                await asyncio.sleep(0.05)
            pid = int(pidfile.read_text())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            return pid

        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            return asyncio.run(run())

    def test_aria2c_nao_fica_orfao(self):
        pid = self.run_cancelled("aria2c")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_curl_nao_fica_orfao(self):
        pid = self.run_cancelled("curl", use_curl=True)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class FilesystemTypeTests(unittest.TestCase):
    MOUNTS = (
        "/dev/nvme0n1p2 / ext4 rw,relatime 0 0\n"
        "/dev/sda1 /mnt/HDD ntfs3 rw,relatime 0 0\n"
        "/dev/sdb1 /mnt/HDD/Jogos\\040PS4 fuseblk rw 0 0\n"
        "/dev/sdc1 /mnt/HDD2 ext4 rw 0 0\n"
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mounts = str(Path(tmp.name) / "mounts")
        Path(self.mounts).write_text(self.MOUNTS)

    def fs(self, path):
        with mock.patch("os.path.realpath", side_effect=lambda p: str(p)):
            return downloader._filesystem_type(Path(path), self.mounts)

    def test_escolhe_o_ponto_de_montagem_mais_especifico(self):
        self.assertEqual(self.fs("/home/veli/x.pkg"), "ext4")
        self.assertEqual(self.fs("/mnt/HDD/Downloads/PS4/jogo.pkg"), "ntfs3")
        self.assertEqual(self.fs("/mnt/HDD"), "ntfs3")

    def test_prefixo_de_nome_nao_confunde_pontos_de_montagem(self):
        self.assertEqual(self.fs("/mnt/HDD2/a.pkg"), "ext4")

    def test_ponto_de_montagem_com_espaco(self):
        self.assertEqual(self.fs("/mnt/HDD/Jogos PS4/a.pkg"), "fuseblk")

    def test_sem_arquivo_de_mounts_devolve_none(self):
        self.assertIsNone(downloader._filesystem_type(Path("/tmp"), "/nao/existe/mounts"))

    def test_ntfs_like(self):
        with mock.patch.object(downloader, "_filesystem_type", side_effect=["ntfs3", "fuseblk", "ext4", None]):
            results = [downloader._is_ntfs_like(Path("/x")) for _ in range(4)]
        self.assertEqual(results, [True, True, False, False])


class EscritaEmNtfsTests(unittest.TestCase):
    """aria2c options chosen for the destination filesystem."""

    def pick(self, setting, ntfs):
        with mock.patch.object(downloader, "ARIA2C_FILE_ALLOCATION", setting), \
                mock.patch.object(downloader, "_is_ntfs_like", return_value=ntfs):
            return downloader._pick_file_allocation(Path("/x")), downloader._pick_piece_selector(Path("/x"))

    def test_auto_em_ntfs_nao_pre_aloca_e_baixa_em_ordem(self):
        self.assertEqual(self.pick("auto", True), ("none", "inorder"))

    def test_auto_fora_do_ntfs_mantem_falloc(self):
        self.assertEqual(self.pick("auto", False), ("falloc", "default"))

    def test_valor_explicito_vale_em_qualquer_sistema(self):
        self.assertEqual(self.pick("prealloc", True)[0], "prealloc")
        self.assertEqual(self.pick("none", False)[0], "none")

    def test_valor_invalido_cai_em_auto(self):
        self.assertEqual(self.pick("xyz", True)[0], "none")
        self.assertEqual(self.pick("xyz", False)[0], "falloc")

    def test_comando_leva_as_opcoes(self):
        cmd = downloader._build_aria2c_cmd(
            "http://h/f.pkg", Path("/d"), "f.pkg", 8, 8, "http://h/",
            file_allocation="none", piece_selector="inorder",
        )
        self.assertIn("--file-allocation=none", cmd)
        self.assertIn("--stream-piece-selector=inorder", cmd)
        self.assertNotIn("--file-allocation=falloc", cmd)

    def test_comando_padrao_continua_com_falloc(self):
        cmd = downloader._build_aria2c_cmd("http://h/f.pkg", Path("/d"), "f.pkg", 8, 8, "http://h/")
        self.assertIn("--file-allocation=falloc", cmd)
        self.assertIn("--stream-piece-selector=default", cmd)


@unittest.skipUnless(shutil.which("aria2c"), "requer aria2c")
class DownloadComOpcoesDeNtfsTests(unittest.TestCase):
    """The real aria2c accepts the NTFS options and still downloads with several connections."""

    def test_baixa_com_varias_conexoes_em_modo_ntfs(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        with FakeHost() as host, \
                mock.patch.object(downloader, "_is_ntfs_like", return_value=True), \
                mock.patch.object(downloader, "ARIA2C_FILE_ALLOCATION", "auto"):
            path = asyncio.run(downloader.download_file(host.url, output_dir=out, retry_delay=0.1))
            self.assertEqual(path.read_bytes(), DATA)
            self.assertGreaterEqual(len(host.ranged("/download/")), 2)


@unittest.skipUnless(shutil.which("aria2c"), "requer aria2c")
class FallocateFalhaTests(unittest.TestCase):
    """If aria2c cannot pre-allocate, the next attempt must not pre-allocate."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin, self.calls = self.tmp / "bin", self.tmp / "calls"
        self.bin.mkdir()
        real = shutil.which("aria2c")
        fake = self.bin / "aria2c"
        # First call: fails exactly like aria2c does on ntfs3. Later calls: the real aria2c.
        fake.write_text(
            "#!/bin/sh\n"
            f'echo "$@" >> "{self.calls}"\n'
            f'if [ "$(wc -l < "{self.calls}")" -eq 1 ]; then\n'
            '  echo "11/29 13:46:51 [ERROR] CUID#9 - Exception caught while allocating file space."\n'
            '  echo "Exception: [AbstractDiskWriter.cc:557] errNum=22 errorCode=17 fallocate failed. cause: Invalid argument"\n'
            "  exit 17\n"
            "fi\n"
            f'exec {real} "$@"\n'
        )
        fake.chmod(0o755)

    def test_repete_sem_pre_alocacao(self):
        out = self.tmp / "dl"
        with FakeHost() as host, \
                mock.patch.object(downloader, "ARIA2C_FILE_ALLOCATION", "falloc"), \
                mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"}):
            path = asyncio.run(downloader.download_file(host.url, output_dir=out, retry_delay=0.1))
        self.assertEqual(path.read_bytes(), DATA)
        first, second = self.calls.read_text().splitlines()[:2]
        self.assertIn("--file-allocation=falloc", first)
        self.assertIn("--file-allocation=none", second)
        self.assertIn("--stream-piece-selector=inorder", second)

    def test_reconhece_a_mensagem_do_aria2c(self):
        self.assertTrue(downloader._is_fallocate_failure(
            ["Exception: [AbstractDiskWriter.cc:557] errNum=22 errorCode=17 fallocate failed. cause: Invalid argument"]
        ))
        self.assertFalse(downloader._is_fallocate_failure(["errorCode=22 status=403"]))
        self.assertFalse(downloader._is_fallocate_failure([]))


class SafeFilenameTests(unittest.TestCase):
    def test_troca_caracteres_que_o_windows_recusa(self):
        self.assertEqual(downloader._safe_filename("God of War: Ragnarok?.pkg"), "God of War_ Ragnarok_.pkg")
        self.assertEqual(downloader._safe_filename('a*b<c>d|e"f.pkg'), "a_b_c_d_e_f.pkg")

    def test_mantem_colchetes_validos_no_ntfs(self):
        self.assertEqual(
            downloader._safe_filename("GOW_PS4-CUSA07408-[DLPSGAME.COM].pkg"),
            "GOW_PS4-CUSA07408-[DLPSGAME.COM].pkg",
        )

    def test_nao_aceita_caminhos(self):
        self.assertEqual(downloader._safe_filename("../../etc/passwd"), "passwd")
        self.assertIsNone(downloader._safe_filename(None))


class UtilitariosTests(unittest.TestCase):
    def test_mask_url_esconde_token_e_query_e_mantem_o_nome_do_arquivo(self):
        token = "e1.AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        masked = downloader.mask_url(f"https://akirabox.com/download/{token}/%5BSPSX%5D-JOGO_UPDATE.pkg?sig=abc")
        self.assertEqual(masked, "https://akirabox.com/download/***/%5BSPSX%5D-JOGO_UPDATE.pkg?***")
        self.assertNotIn(token, downloader._mask_urls_in_text(f"URI=https://x.com/d/{token}/a.pkg"))

    def test_log_do_comando_nao_vaza_cookie_nem_token(self):
        token = "e1.AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        cmd = ["aria2c", "--header=Cookie: sessao=segredo", f"https://x.com/download/{token}/a.pkg"]
        logged = downloader._loggable_cmd(cmd)
        self.assertNotIn("segredo", logged)
        self.assertNotIn(token, logged)

    def test_status_http_e_lido_em_ingles_e_em_portugues(self):
        for text in ("errorCode=22 The response status is not successful. status=403",
                     "errorCode=22 O estado da resposta não obteve sucesso. estado=403"):
            self.assertEqual(downloader.STATUS_REGEX.search(text).group(1), "403")

    def test_aria2c_roda_com_idioma_c(self):
        env = downloader._aria2_env()
        self.assertEqual((env["LC_ALL"], env["LANGUAGE"]), ("C", "C"))

    def test_tamanho_divergente_descarta_o_arquivo(self):
        path = Path(tempfile.mkdtemp()) / "f.pkg"
        path.write_bytes(b"x" * 100)
        downloader._enforce_expected_size(path, None)
        downloader._enforce_expected_size(path, 100)
        self.assertTrue(path.exists())
        with self.assertRaises(downloader.DownloadError):
            downloader._enforce_expected_size(path, 200)
        self.assertFalse(path.exists())


class LinkDeadPreResolutionTests(unittest.TestCase):
    """The gateway pre-resolution runs before aria2c, so no download tool is needed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def download_with_probe(self, status):
        probe = downloader.ProbeResult(status=status, final_url="https://download.akirabox.com/uploads/x.rar")
        with mock.patch.object(downloader, "_probe_with_curl", mock.AsyncMock(return_value=probe)):
            return asyncio.run(downloader.download_file("https://akirabox.com/download/tok/x.rar", output_dir=self.dir))

    def test_404_do_cdn_em_link_novo_e_arquivo_morto(self):
        for status in (404, 410):
            with self.subTest(status=status):
                with self.assertRaises(downloader.LinkDeadError) as ctx:
                    self.download_with_probe(status)
                self.assertEqual(ctx.exception.http_status, status)

    def test_link_morto_continua_sendo_um_link_expirado_para_quem_trata_o_erro_base(self):
        with self.assertRaises(downloader.LinkExpiredError):
            self.download_with_probe(404)

    def test_403_e_401_sao_expirados_mas_nao_mortos(self):
        for status in (401, 403):
            with self.subTest(status=status):
                with self.assertRaises(downloader.LinkExpiredError) as ctx:
                    self.download_with_probe(status)
                self.assertNotIsInstance(ctx.exception, downloader.LinkDeadError)


if __name__ == "__main__":
    unittest.main()
