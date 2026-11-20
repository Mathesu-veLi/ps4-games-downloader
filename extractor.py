import asyncio
import logging
from pathlib import Path
from typing import List, Optional


logger = logging.getLogger(__name__)


def _password_args(tool: str, pwd: str) -> List[str]:
    """Argumento de senha de cada ferramenta.

    Um `-p` vazio faz unrar/7z perguntarem a senha no terminal e travarem o bot;
    sem senha, o unrar recebe `-p-` e o 7z fica sem a opção.
    """
    if pwd:
        return [f"-p{pwd}"]
    return ["-p-"] if tool == "unrar" else []


def _mask_password(cmd: List[str]) -> str:
    """Junta o comando para o log escondendo a senha (-p<senha>)."""
    return " ".join("-p***" if part.startswith("-p") and part != "-p-" else part for part in cmd)


async def extract_and_cleanup(file_path: Path, password: Optional[str] = None) -> List[Path]:
    """
    Verifica se o arquivo baixado é um .pkg ou arquivo compactado (.rar, .zip, .7z).
    Se for compactado, descompacta com a senha fornecida (ou padrão),
    exclui os arquivos compactados para liberar espaço no disco e retorna os .pkg encontrados.
    """
    file_path = Path(file_path)
    if not file_path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {file_path}")

    # Se já é um PKG direto, não precisa extrair
    if file_path.suffix.lower() == ".pkg":
        logger.info(f"O arquivo {file_path.name} já é um .pkg direto.")
        return [file_path]

    extract_dir = file_path.parent
    pwd = password or ""
    logger.info(
        f"Iniciando descompactação de {file_path.name} "
        f"({'com senha' if pwd else 'sem senha'})"
    )

    # Se for RAR (incluindo multi-parte part01.rar / part1.rar)
    is_rar = any(ext in file_path.name.lower() for ext in [".rar", ".r00", ".r01"])
    success = False

    if is_rar:
        # Tenta primeiro com unrar
        unrar_cmd = [
            "unrar",
            "x",
            *_password_args("unrar", pwd),
            "-o+",
            "-y",
            str(file_path),
            str(extract_dir) + "/"
        ]
        logger.info(f"Executando unrar: {_mask_password(unrar_cmd)}")
        proc = await asyncio.create_subprocess_exec(*unrar_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode == 0:
            success = True
        else:
            logger.warning(f"unrar retornou erro ({proc.returncode}): {err.decode(errors='replace')}. Tentando 7z...")

    # Se não for RAR ou se unrar falhar, tenta com 7z
    if not success:
        seven_zip_cmd = [
            "7z",
            "x",
            *_password_args("7z", pwd),
            f"-o{extract_dir}",
            "-y",
            str(file_path)
        ]
        logger.info(f"Executando 7z: {_mask_password(seven_zip_cmd)}")
        proc = await asyncio.create_subprocess_exec(*seven_zip_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode == 0:
            success = True
        else:
            raise RuntimeError(f"Falha na extração de {file_path.name}: {err.decode(errors='replace')}")

    # Localiza todos os PKGs resultantes
    pkg_files = sorted(extract_dir.glob("*.pkg"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not pkg_files:
        raise FileNotFoundError(f"Nenhum arquivo .pkg encontrado após extrair {file_path.name}")

    logger.info(f"Extração concluída com sucesso! PKGs encontrados: {[f.name for f in pkg_files]}")

    # Limpeza dos arquivos compactados para poupar espaço em disco
    archive_patterns = ["*.rar", "*.zip", "*.7z", "*.r[0-9][0-9]"]
    for pat in archive_patterns:
        for arch_file in extract_dir.glob(pat):
            try:
                arch_file.unlink()
                logger.info(f"Arquivo compactado removido para liberar espaço: {arch_file.name}")
            except Exception as e:
                logger.warning(f"Erro ao remover arquivo temporário {arch_file}: {e}")

    return pkg_files
