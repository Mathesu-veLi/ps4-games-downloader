import json
import logging
import re
import shutil
import threading
import traceback
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import config


LOGS_DIR = Path(getattr(config, "LOGS_DIR", config.BASE_DIR / "logs"))
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Evita que tokens de bots do Telegram vazem para os logs (ex.: URLs do httpx).
_TELEGRAM_TOKEN_RE = re.compile(r"(bot\d+:)[A-Za-z0-9_-]+")


def _redact_secrets(text: str) -> str:
    return _TELEGRAM_TOKEN_RE.sub(r"\1***", text)

# Logger ativo no contexto da task/solicitação atual. O ContextVar permite que
# múltiplas requisições simultâneas no Telegram mantenham logs separados.
_ACTIVE_LOGGER: ContextVar[Optional["GameLogger"]] = ContextVar(
    "active_game_logger", default=None
)
_CAPTURE_HANDLER_INSTALLED = False


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}min {seconds}s"
    if minutes:
        return f"{minutes}min {seconds}s"
    return f"{seconds}s"


class _GameLogCapture(logging.Handler):
    """
    Encaminha tudo que passa pelo módulo `logging` (catalog, llm_parser,
    downloader, extractor, resolver, ps4_installer...) para o GameLogger ativo.
    """

    def emit(self, record: logging.LogRecord) -> None:
        game_logger = _ACTIVE_LOGGER.get()
        if game_logger is None:
            return
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info))
            game_logger.log(
                message,
                section=record.name,
                level=record.levelname,
            )
        except Exception:
            # Nunca deixe uma falha de log derrubar a aplicação.
            pass


def _install_capture_handler() -> None:
    global _CAPTURE_HANDLER_INSTALLED
    if _CAPTURE_HANDLER_INSTALLED:
        return

    root = logging.getLogger()
    if not any(isinstance(handler, _GameLogCapture) for handler in root.handlers):
        root.addHandler(_GameLogCapture())
    _CAPTURE_HANDLER_INSTALLED = True


class GameLogger:
    """
    Gera um arquivo de log detalhado e estruturado para cada solicitação de jogo.
    O log é pensado para inspeção humana e por agentes de IA, contendo contexto de
    execução, comandos do sistema, respostas da LLM, linhas de log dos módulos e
    stacktraces completos.

    Uso recomendado:

        with GameLogger("Bloodborne", user_info="CLI") as glog:
            glog.section("Busca no catálogo")
            glog.log("Pesquisando...")

    Enquanto o GameLogger estiver ativo, todas as chamadas de `logging` da
    aplicação também são gravadas automaticamente neste arquivo.
    """

    def __init__(self, query: str, user_info: str = "CLI / Desconhecido"):
        self.query = query
        self.user_info = user_info
        self.started_at = datetime.now()
        self.finished_at: Optional[datetime] = None

        safe_query = "".join(c if c.isalnum() else "-" for c in query.strip()).strip("-")
        safe_query = re.sub(r"-+", "-", safe_query) or "game"
        timestamp = self.started_at.strftime("%d-%m-%Y-%H-%M-%S")
        self.filename = f"{safe_query}-{timestamp}.log"
        self.filepath = LOGS_DIR / self.filename

        # Evita sobrescrever logs quando duas solicitações iguais chegam no mesmo segundo.
        suffix = 1
        while self.filepath.exists():
            self.filename = f"{safe_query}-{timestamp}-{suffix}.log"
            self.filepath = LOGS_DIR / self.filename
            suffix += 1

        self._lock = threading.Lock()
        self._closed = False
        self._token = None
        self._device_file = open(self.filepath, "w", encoding="utf-8")

        self._write(self._build_header())
        self._activate()

    @classmethod
    def resume(cls, filepath: str | Path, user_info: str = "Retomada") -> "GameLogger":
        """
        Reabre um log existente em modo append. Usado quando uma instalação
        pendente é retomada depois que o PS4 é ligado.
        """
        instance = cls.__new__(cls)
        instance.query = ""
        instance.user_info = user_info
        instance.started_at = datetime.now()
        instance.finished_at = None
        instance.filepath = Path(filepath)
        instance.filename = instance.filepath.name
        instance._lock = threading.Lock()
        instance._closed = False
        instance._token = None
        instance._device_file = open(instance.filepath, "a", encoding="utf-8")
        instance.section(f"RETOMANDO LOG - {user_info}")
        instance._activate()
        return instance

    # ------------------------------------------------------------------
    # Cabeçalho / ciclo de vida
    # ------------------------------------------------------------------
    def _build_header(self) -> str:
        try:
            total, used, free = shutil.disk_usage(config.DOWNLOAD_DIR)
            free_gb = free // (2**30)
            total_gb = total // (2**30)
            disk_info = f"{free_gb} GB livres de {total_gb} GB"
        except Exception:
            disk_info = "Não disponível"

        header = [
            "=" * 70,
            "PS4 GAMES DOWNLOADER - LOG DE EXECUÇÃO",
            f"Arquivo: {self.filename}",
            f"Data/Hora: {self.started_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Solicitante: {self.user_info}",
            f"Busca Solicitada: '{self.query}'",
            "-" * 70,
            "CONTEXTO DO AMBIENTE:",
            f"• Console Alvo: {config.PS4_MODEL.value} (FW {config.PS4_FIRMWARE} - {config.PS4_HEN_VERSION})",
            f"• Rede: PS4 em {config.PS4_IP}:{config.PS4_PORT} | PC Host em {config.PC_IP}",
            f"• Provedor LLM: {config.LLM_PROVIDER} (Modelo: {config.LLM_MODEL})",
            f"• Preferência: idioma {config.PREFERRED_LANGUAGE} | regiões {' > '.join(r.value for r in config.PREFERRED_REGIONS)}",
            f"• Pasta de Destino: {config.DOWNLOAD_DIR} ({disk_info})",
            "• Site Catálogo: https://dlpsgame.com",
            f"• Diretório de Logs: {LOGS_DIR}",
            "=" * 70,
            "",
        ]
        return "\n".join(header)

    def _activate(self) -> None:
        _install_capture_handler()
        self._token = _ACTIVE_LOGGER.set(self)

    def __enter__(self) -> "GameLogger":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is not None:
            self.log_error("execução", exc, tb=tb)
        self.finish(status="FALHOU" if exc is not None else "CONCLUÍDO")
        return False

    def finish(self, status: str = "CONCLUÍDO", summary: Optional[str] = None) -> None:
        """Encerra o log com um resumo e o tempo total de execução."""
        if self._closed:
            return

        self.finished_at = datetime.now()
        elapsed = (self.finished_at - self.started_at).total_seconds()
        lines = [
            "",
            "-" * 70,
            f"RESULTADO FINAL: {status}",
            f"Encerrado em: {self.finished_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Tempo total: {_format_duration(elapsed)}",
        ]
        if summary:
            lines.append(f"Resumo: {summary}")
        lines.append(f"Arquivo: {self.filepath}")
        lines.append("=" * 70)
        lines.append("")
        self._write("\n".join(lines))

        if self._token is not None:
            try:
                _ACTIVE_LOGGER.reset(self._token)
            except ValueError:
                # Contexto diferente do que ativou o logger (ex.: callback tardio).
                pass
            self._token = None

        with self._lock:
            if not self._device_file.closed:
                self._device_file.close()
        self._closed = True

    def close(self) -> None:
        """Alias compatível para `finish()`."""
        self.finish()

    # ------------------------------------------------------------------
    # Escrita
    # ------------------------------------------------------------------
    def _write(self, text: str) -> None:
        text = _redact_secrets(text)
        with self._lock:
            if self._device_file.closed:
                return
            self._device_file.write(text)
            if not text.endswith("\n"):
                self._device_file.write("\n")
            self._device_file.flush()

    def _timestamp(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def log(self, message: Any, section: str = "INFO", level: str = "") -> None:
        """Grava uma linha de log. Compatível com `glog.log("mensagem")`."""
        if self._closed:
            return

        section_tag = f"[{str(section).upper()}]"
        level_tag = f" [{level.upper()}]" if level else ""
        message_str = str(message)
        lines = message_str.splitlines() or [""]
        entry = f"[{self._timestamp()}] {section_tag}{level_tag} {lines[0]}\n"
        for line in lines[1:]:
            entry += f"    {line}\n"
        self._write(entry)

    def section(self, title: str) -> None:
        """Cria um separador visual para uma etapa do processo."""
        self._write(
            f"\n[{self._timestamp()}] {'=' * 58}\n"
            f"[{self._timestamp()}] ETAPA: {title}\n"
            f"[{self._timestamp()}] {'=' * 58}\n"
        )

    def log_json(self, title: str, data: Any, section: str = "JSON") -> None:
        """Grava uma estrutura JSON identada (dict, list ou modelo Pydantic)."""
        if hasattr(data, "model_dump"):
            data = data.model_dump()
        formatted = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        self.log(f"{title}:\n{formatted}", section=section)

    def log_command(self, command: Any, cwd: Optional[Path] = None) -> None:
        """Registra um comando de sistema que será executado."""
        if isinstance(command, (list, tuple)):
            command = " ".join(str(part) for part in command)
        location = f" (cwd: {cwd})" if cwd else ""
        self.log(f"{command}{location}", section="comando")

    def log_llm_exchange(
        self,
        provider: str,
        model: str,
        prompt_chars: int,
        response: str,
        duration_ms: Optional[float] = None,
    ) -> None:
        """Registra a resposta bruta da LLM e o tamanho do prompt enviado.

        O texto do prompt não é gravado: as instruções fixas só poluíam o log e as
        postagens candidatas já são registradas, formatadas, na etapa de análise.
        """
        duration = f" em {duration_ms:.0f} ms" if duration_ms is not None else ""
        self.section(f"LLM: {provider} / {model}{duration}")
        self.log(f"Prompt enviado: {prompt_chars} caracteres (texto omitido)", section="llm-prompt")
        self.log(f"Resposta recebida ({len(response)} caracteres):", section="llm-resposta")
        self._write(response.rstrip() + "\n")

    def log_error(
        self,
        section: str,
        exc: Optional[BaseException] = None,
        tb: Optional[Any] = None,
    ) -> None:
        """Grava um erro com stacktrace completo."""
        if self._closed:
            return

        if exc is not None:
            if tb is not None:
                stack = "".join(traceback.format_exception(type(exc), exc, tb))
            else:
                stack = "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                )
            error_text = str(exc)
        else:
            stack = traceback.format_exc()
            error_text = "Erro capturado (ver stacktrace)"

        entry = (
            "\n" + "!" * 70 + "\n"
            f"[{self._timestamp()}] [ERRO EM {str(section).upper()}]: {error_text}\n"
            f"STACKTRACE COMPLETO:\n{stack}"
            + "!" * 70 + "\n\n"
        )
        self._write(entry)


def get_active_logger() -> Optional[GameLogger]:
    """Retorna o GameLogger ativo no contexto atual, se houver."""
    return _ACTIVE_LOGGER.get()


def log_event(message: str, section: str = "INFO") -> None:
    """Atalho para logar no GameLogger ativo sem precisar passá-lo adiante."""
    game_logger = get_active_logger()
    if game_logger is not None:
        game_logger.log(message, section=section)


def log_llm_exchange(
    provider: str,
    model: str,
    prompt_chars: int,
    response: str,
    duration_ms: Optional[float] = None,
) -> None:
    """Atalho para registrar uma interação com a LLM no log ativo."""
    game_logger = get_active_logger()
    if game_logger is not None:
        game_logger.log_llm_exchange(
            provider=provider,
            model=model,
            prompt_chars=prompt_chars,
            response=response,
            duration_ms=duration_ms,
        )
