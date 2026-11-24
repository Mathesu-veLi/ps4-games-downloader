"""Servidor HTTP leve (stdlib) para expor .pkgs locais ao Remote PKG Installer do PS4.

O Remote PKG Installer roda no PS4 (porta 12801) e baixa o .pkg sozinho a partir de
uma URL HTTP. Este módulo sobe um servidor HTTP simples na máquina do PC servindo a
pasta que contém o(s) .pkg(s) pronto(s), gerando URLs diretas do tipo::

    http://<PC_IP>:<RPI_HTTP_PORT>/<arquivo>.pkg

O servidor é iniciado por vez e desligado após o uso. Não adiciona dependências
externas: usa apenas ``http.server`` da stdlib do Python.
"""

from __future__ import annotations

import logging
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Instância global do servidor (único por processo). Mantida para permitir shutdown.
_server: Optional[ThreadingHTTPServer] = None
_server_thread: Optional[threading.Thread] = None
_server_bound_address: Optional[tuple[str, int]] = None


class _QuietHandler(SimpleHTTPRequestHandler):
    """Handler que suprime logs de acesso e suporta Range requests.

    O Remote PKG Installer do PS4 baixa o cabeçalho do .pkg usando o header
    ``Range`` (requisições parciais). O ``SimpleHTTPRequestHandler`` padrão não
    responde a esses cabeçalhos, o que causa ``BrokenPipe`` e falha na
    instalação. Este handler intercepta ``Range`` e responde com
    ``206 Partial Content`` + ``Content-Range`` quando aplicável.
    """

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        logger.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:
        """Atende GET com suporte a Range requests."""
        self._serve_with_range()

    def do_HEAD(self) -> None:
        """Atende HEAD com suporte a Range requests."""
        self._serve_with_range(head_only=True)

    def _parse_range(self, range_header: Optional[str], file_size: int) -> Optional[tuple[int, int]]:
        """Parseia um header Range (ex: 'bytes=0-1023') e retorna (start, end).

        Retorna None se o header for inválido ou não satisfazível.
        """
        if not range_header or not range_header.lower().startswith("bytes="):
            return None
        spec = range_header.split("=", 1)[1].strip()
        if "-" not in spec:
            return None
        start_s, end_s = spec.split("-", 1)
        start_s = start_s.strip()
        end_s = end_s.strip()
        try:
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else file_size - 1
        except ValueError:
            return None
        if start < 0 or end >= file_size or start > end:
            return None
        return start, end

    def _send_range_response(
        self,
        path: str,
        start: int,
        end: int,
        file_size: int,
        content_type: str,
        head_only: bool = False,
    ) -> None:
        """Envia uma resposta 206 Partial Content para o intervalo solicitado."""
        length = end - start + 1
        self.send_response(206)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(remaining, 64 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    def _serve_with_range(self, head_only: bool = False) -> None:
        """Lógica compartilhada para GET/HEAD com suporte a Range."""
        try:
            # Usa a mesma lógica de tradução de caminho do SimpleHTTPRequestHandler.
            # translate_path resolve o caminho relativo ao diretório de trabalho.
            translated_path = self.translate_path(self.path)
        except Exception:
            self.send_error(500, "Internal Server Error")
            return

        # Se for um diretório, lista (comportamento padrão do SimpleHTTPRequestHandler).
        if os.path.isdir(translated_path):
            # Delegar para o handler padrão para listagem de diretório.
            if head_only:
                self.send_response(200)
                self.send_header("Content-Type", "text/html;charset=utf-8")
                self.end_headers()
            else:
                super().do_GET()
            return

        if not os.path.exists(translated_path):
            self.send_error(404, "File not found")
            return

        if not os.path.isfile(translated_path):
            self.send_error(403, "Forbidden")
            return

        file_size = os.path.getsize(translated_path)
        content_type = self.guess_type(translated_path)
        range_header = self.headers.get("Range")

        parsed = self._parse_range(range_header, file_size)
        if parsed is not None:
            self._send_range_response(
                translated_path, parsed[0], parsed[1], file_size, content_type, head_only=head_only
            )
            return

        # Sem Range (ou inválido): resposta completa 200.
        if head_only:
            self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Content-Type", content_type)
            self.end_headers()
            return

        # Delegar para o handler padrão para resposta completa.
        super().do_GET()


def _detect_pc_ip() -> str:
    """Tenta detectar o IP da máquina na rede local."""
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "0.0.0.0"


def start_http_server(directory: Path | str, port: int, bind: Optional[str] = None) -> tuple[str, int]:
    """Inicia um ThreadingHTTPServer servindo `directory` em `bind:port`.

    Se a porta solicitada já estiver ocupada por outro processo, tenta portas
    subsequentes (port+1, port+2, ...) até encontrar uma livre.

    Retorna uma tupla ``(host, porta_real)`` com o endereço em que o servidor
    está ouvindo e a porta efetivamente usada.
    """
    global _server, _server_thread, _server_bound_address

    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f"Directory not found: {directory}")

    host = bind or _detect_pc_ip()
    if host == "0.0.0.0":
        # 0.0.0.0 não é útil para montar URL externa; tenta detectar IP real.
        host = _detect_pc_ip() or "127.0.0.1"

    # Se já existe servidor nosso rodando na mesma porta e mesmo diretório, reutiliza.
    if _server is not None and _server_bound_address == (host, port):
        logger.info(
            "HTTP server already running on %s:%s serving %s", host, port, directory
        )
        return host, port

    # Para um eventual servidor anterior nosso antes de subir um novo.
    stop_http_server()

    # Tenta bindar na porta solicitada; se estiver ocupada, tenta portas seguintes.
    chosen_port: Optional[int] = None
    bind_error: Optional[OSError] = None
    for candidate in range(port, port + 50):
        try:
            test = ThreadingHTTPServer((host, candidate), _QuietHandler)
            test.server_close()
            chosen_port = candidate
            break
        except OSError as exc:
            bind_error = exc
            continue

    if chosen_port is None:
        raise OSError(
            f"Could not bind HTTP server on {host} port {port}..{port+49}: {bind_error}"
        )

    port = chosen_port

    # Muda o diretório de trabalho do thread do servidor para que SimpleHTTPRequestHandler
    # sirva os arquivos da pasta alvo.
    original_cwd = os.getcwd()

    def _run() -> None:
        os.chdir(directory)
        try:
            server = ThreadingHTTPServer((host, port), _QuietHandler)
            _server = server
            _server_bound_address = (host, port)
            logger.info("HTTP server listening on http://%s:%s (serving %s)", host, port, directory)
            server.serve_forever()
        except OSError as exc:
            logger.warning("Could not bind HTTP server to %s:%s: %s", host, port, exc)
        finally:
            os.chdir(original_cwd)

    _server_thread = threading.Thread(target=_run, daemon=True)
    _server_thread.start()

    return host, port


def stop_http_server() -> None:
    """Desliga o servidor HTTP local, se estiver rodando."""
    global _server, _server_thread, _server_bound_address

    if _server is not None:
        try:
            _server.shutdown()
            _server.server_close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error shutting down HTTP server: %s", exc)
        _server = None
        _server_bound_address = None

    if _server_thread is not None:
        _server_thread = None


def build_pkg_url(pkg_path: Path | str, port: int, bind: Optional[str] = None) -> str:
    """Monta a URL direta HTTP para um .pkg, iniciando o servidor se necessário.

    O servidor serve a *pasta pai* do .pkg, então a URL aponta diretamente para o
    arquivo pelo nome.
    """
    pkg_path = Path(pkg_path).resolve()
    if not pkg_path.exists():
        raise FileNotFoundError(f"PKG file not found: {pkg_path}")

    host, real_port = start_http_server(pkg_path.parent, port, bind=bind)
    return f"http://{host}:{real_port}/{pkg_path.name}"
