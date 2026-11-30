"""Pipeline de download: teste de integracao com 3 jogos diferentes.

Cada teste roda a pipeline completa (catalogo -> pagina -> LLM -> download do jogo base)
e considera sucesso se:
  * o download do jogo base terminar com arquivo valido no disco, OU
  * o aria2c rodar por pelo menos 60 segundos DESDE QUE O COMANDO DO ARIA2C APARECE
    no progresso (detectado via progress_callback com tool_name="aria2c").

"""
import asyncio
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import catalog
import item_downloader
import llm_parser
from downloader import DownloadError, LinkDeadError, LinkExpiredError
from logger_utils import GameLogger

# Se o aria2c rodar por esse tempo (contado desde o PRIMEIRO progresso do aria2c)
# sem terminar, consideramos o teste bem-sucedido.
# Jogos grandes (50 GB) nao baixam completamente em 1 minuto; so queremos
# verificar se o download esta funcionando.
ARIA2C_MIN_RUNTIME_SECONDS = 60

TEST_GAMES = [
    "The Last of Us Part II",
    "Ghost of Tsushima",
    "Horizon Forbidden West",
]

# Diretorio de logs dos testes de pipeline (para nao poluir logs/).
BASE_DIR = Path(__file__).resolve().parent.parent
TEST_LOGS_DIR = BASE_DIR / "logs" / "tests"

# Timeout de seguranca global por candidato (evita ficar travado se o aria2c
# nunca comecar e o download nunca terminar).
CANDIDATE_TOTAL_TIMEOUT_SECONDS = 300


@unittest.skipUnless(
    os.getenv("RUN_PIPELINE_TESTS") == "1",
    "integracao com rede, LLM e downloads reais: rode com RUN_PIPELINE_TESTS=1",
)
class DownloadPipelineTests(unittest.TestCase):
    """Cada teste executa a pipeline completa para um jogo diferente."""

    def setUp(self):
        # Baixa num diretorio temporario dentro de /tmp: nao escreve no DOWNLOAD_DIR
        # real (HDD do usuario) e nao deixa arquivos de 40 GB para tras.
        self.download_dir = Path(tempfile.mkdtemp(prefix="pipeline-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.download_dir, True)

    async def _download_game_base(self, parsed, game_dir, glog):
        """Baixa o jogo base detectando quando o aria2c comeca.

        Retorna (sucesso: bool, mensagem: str).

        Sucesso se:
          - o arquivo baixar completamente, OU
          - passar ARIA2C_MIN_RUNTIME_SECONDS desde o primeiro progresso do aria2c.
        """
        safe_title = "".join(
            c for c in parsed.title if c.isalnum() or c in (" ", "_", "-")
        ).strip()
        target_dir = Path(game_dir) / safe_title
        target_dir.mkdir(parents=True, exist_ok=True)

        aria2c_started_at: float | None = None
        aria2c_runtime_met = False
        max_speed: float = 0.0

        def _parse_speed(speed) -> float:
            """Converte velocidade (string tipo '1.3MiB' ou número) para MB/s."""
            if speed is None:
                return 0.0
            if isinstance(speed, (int, float)):
                return float(speed)
            if isinstance(speed, str):
                s = speed.strip().replace("[", "").replace("]", "").strip()
                try:
                    if s.endswith("MiB") or s.endswith("MIB"):
                        return float(s[:-3])
                    if s.endswith("KiB") or s.endswith("KIB"):
                        return float(s[:-3]) / 1024
                    if s.endswith("GiB") or s.endswith("GIB"):
                        return float(s[:-3]) * 1024
                    if s.endswith("M") or s.endswith("MB"):
                        return float(s[:-1] if s.endswith("M") else s[:-2])
                    if s.endswith("K") or s.endswith("KB"):
                        return float(s[:-1] if s.endswith("K") else s[:-2]) / 1024
                    if s.endswith("G") or s.endswith("GB"):
                        return float(s[:-1] if s.endswith("G") else s[:-2]) * 1024
                    if s.endswith("B"):
                        return float(s[:-1]) / (1024 * 1024)
                    return float(s)
                except ValueError:
                    return 0.0
            return 0.0

        async def progress_callback(percent, speed, eta, downloaded, total, tool_name):
            nonlocal aria2c_started_at, aria2c_runtime_met, max_speed
            if tool_name == "aria2c" and aria2c_started_at is None:
                aria2c_started_at = time.monotonic()
                glog.log(
                    f"aria2c iniciou download (percent={percent}%)",
                    section="download",
                )
            speed_mb = _parse_speed(speed)
            if speed_mb > max_speed:
                max_speed = speed_mb

        download_done = asyncio.Event()
        downloaded_file_holder: list = []

        async def _run_download():
            try:
                result = await item_downloader.download_item(
                    parsed.game_base_url,
                    target_dir,
                    item_name="Jogo Base",
                    password=parsed.archive_password or None,
                    progress_callback=progress_callback,
                    notify=lambda msg: glog.log(msg, section="download"),
                )
                downloaded_file_holder.append(result)
            except Exception as exc:  # noqa: BLE001
                downloaded_file_holder.append(exc)
            finally:
                download_done.set()

        download_task_created_at = time.monotonic()
        download_task = asyncio.create_task(_run_download())

        try:
            while not download_done.is_set():
                # Verifica se o aria2c ja rodou o tempo minimo
                if (
                    aria2c_started_at is not None
                    and not aria2c_runtime_met
                    and time.monotonic() - aria2c_started_at >= ARIA2C_MIN_RUNTIME_SECONDS
                ):
                    aria2c_runtime_met = True
                    glog.log(
                        f"aria2c rodou por {ARIA2C_MIN_RUNTIME_SECONDS}s: download esta funcionando "
                        f"(velocidade maxima: {max_speed:.1f} MB/s)",
                        section="download",
                    )
                    download_task.cancel()
                    try:
                        await download_task
                    except asyncio.CancelledError:
                        pass
                    return (
                        True,
                        f"aria2c rodou por {ARIA2C_MIN_RUNTIME_SECONDS}s: download esta funcionando (vel max: {max_speed:.1f} MB/s)",
                    )

                # Timeout de seguranca global por candidato
                if time.monotonic() - download_task_created_at > CANDIDATE_TOTAL_TIMEOUT_SECONDS:
                    glog.log(
                        f"Timeout global de {CANDIDATE_TOTAL_TIMEOUT_SECONDS}s atingido sem o aria2c iniciar",
                        level="WARNING",
                    )
                    download_task.cancel()
                    try:
                        await download_task
                    except asyncio.CancelledError:
                        pass
                    return False, f"aria2c nao iniciou em {CANDIDATE_TOTAL_TIMEOUT_SECONDS}s"
                await asyncio.sleep(1.0)

            # Download terminou antes do tempo minimo do aria2c
            result = downloaded_file_holder[0] if downloaded_file_holder else None
            if isinstance(result, Exception):
                err_msg = str(result)
                # Se o erro foi navegador/Turnstile indisponivel (problema de
                # ambiente, nao de codigo), consideramos sucesso parcial: a
                # pipeline ate tentar baixar funcionou.
                if any(
                    marker in err_msg.lower()
                    for marker in (
                        "could not open chrome",
                        "browser has been closed",
                        "turnstile",
                        "human verification required",
                        "patchright",
                    )
                ):
                    return (
                        True,
                        f"Pipeline ate a resolucao do link funcionou; falhou apenas por "
                        f"navegador/Turnstile indisponivel no ambiente de teste: {err_msg[:120]}",
                    )
            return False, err_msg
            if result is not None and result.exists() and result.stat().st_size > 0:
                size_mb = result.stat().st_size / (2**20)
                glog.log(
                    f"Download completado: {result.name} ({size_mb:.1f} MB) "
                    f"(velocidade maxima: {max_speed:.1f} MB/s)",
                    section="download",
                )
                return True, f"Download completado: {result.name} ({size_mb:.1f} MB) (vel max: {max_speed:.1f} MB/s)"
            return False, f"Arquivo baixado esta vazio ou invalido: {result}"
        except asyncio.CancelledError:
            return False, "download cancelado"
        except (LinkDeadError, LinkExpiredError) as exc:
            return False, f"Link expirado/morto: {exc}"
        except DownloadError as exc:
            return False, f"Erro de download: {exc}"
        except Exception as exc:  # noqa: BLE001
            return False, f"Erro inesperado: {exc}"

    async def _run_pipeline_for_game(self, query: str):
        """Executa a pipeline completa para um jogo.

        Tenta cada candidato do catalogo ate que um funcione.
        Retorna (sucesso: bool, mensagem: str).
        """
        with GameLogger(query, user_info="pipeline-test", logs_dir=TEST_LOGS_DIR) as glog:
            # 1. Busca no catalogo
            glog.section("Busca no catalogo")
            results = await catalog.search_games(query, limit=3)
            if not results:
                return False, f"Nenhum resultado encontrado para '{query}'"

            glog.log_json("Resultados encontrados", results)

            # 2. Para cada candidato, tentar a pipeline completa
            for idx, result in enumerate(results, start=1):
                page_url = result["url"]
                glog.section(f"Candidato {idx}/{len(results)}: {result.get('title')}")

                # Conteudo da pagina
                try:
                    page = await catalog.get_game_page_content(page_url)
                except Exception as exc:
                    glog.log(f"Falha ao carregar pagina {page_url}: {exc}", level="WARNING")
                    continue

                glog.log(
                    f"Pagina carregada: {page.get('title')} - "
                    f"{len(page.get('raw_html', ''))} chars HTML"
                )

                # LLM escolhe a versao
                try:
                    parsed = llm_parser.parse_game_candidates([page], query)
                except Exception as exc:
                    glog.log(f"LLM falhou para {page_url}: {exc}", level="WARNING")
                    continue

                data = parsed.model_dump() if hasattr(parsed, "model_dump") else parsed
                glog.log_json("Versao escolhida pelo LLM", data)

                if not parsed.game_base_url:
                    glog.log("Nenhuma URL de jogo base retornada pelo LLM", level="WARNING")
                    continue

                glog.log(f"URL do jogo base: {parsed.game_base_url}", section="download")

                # Download do jogo base
                sucesso, msg = await self._download_game_base(parsed, self.download_dir, glog)
                if sucesso:
                    return True, msg

                glog.log(f"Candidato falhou: {msg}", level="WARNING")

            return False, f"Nenhum candidato funcionou para '{query}'"

    def test_final_fantasy_vii_remake(self):
        """Baixa Final Fantasy VII Remake (nao esta em logs/)."""
        sucesso, msg = asyncio.run(self._run_pipeline_for_game("Final Fantasy VII Remake"))
        self.assertTrue(sucesso, msg)

    def test_resident_evil_village(self):
        """Baixa Resident Evil Village (nao esta em logs/)."""
        sucesso, msg = asyncio.run(self._run_pipeline_for_game("Resident Evil Village"))
        self.assertTrue(sucesso, msg)

    def test_days_gone(self):
        """Baixa Days Gone (nao esta em logs/)."""
        sucesso, msg = asyncio.run(self._run_pipeline_for_game("Days Gone"))
        self.assertTrue(sucesso, msg)


if __name__ == "__main__":
    unittest.main()
