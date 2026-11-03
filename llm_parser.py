import json
from typing import List, Optional
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from config import GEMINI_API_KEY, GEMINI_MODEL, DEFAULT_ARCHIVE_PASSWORD


class DownloadItem(BaseModel):
    name: str = Field(description="Nome do item (ex: Jogo Base, Update 1.09, DLCs)")
    url: str = Field(description="URL de download extraída (preferindo Akirabox)")
    server: str = Field(description="Nome do servidor (ex: Akirabox, 1fichier, VikingFile, etc.)")


class SelectedGameRelease(BaseModel):
    title: str = Field(description="Título do jogo")
    cusa: str = Field(description="Código CUSA da versão (ex: CUSA03173)")
    region: str = Field(description="Região (ex: USA, EUR, JPN)")
    has_portuguese_audio: bool = Field(description="Se possui áudio/voz em português")
    has_portuguese_subtitles: bool = Field(description="Se possui legendas em português")
    audio_languages: List[str] = Field(description="Lista de idiomas de áudio disponíveis")
    subtitle_languages: List[str] = Field(description="Lista de idiomas de legenda disponíveis")
    reason_for_choice: str = Field(description="Explicação concisa do porquê essa versão foi selecionada segundo as regras de idioma")
    archive_password: str = Field(description="Senha para descompactar os arquivos encontrada na página (ou DLPSGAME.COM)")
    game_base_url: Optional[str] = Field(description="Link de download do jogo base (Akirabox preferencial)")
    update_url: Optional[str] = Field(description="Link de download da atualização oficial mais recente (Akirabox preferencial)")
    dlc_urls: List[str] = Field(default_factory=list, description="Lista de links de download das DLCs (Akirabox preferencial)")


PROMPT_TEMPLATE = """Você é um especialista em extração e curadoria de dados de páginas de download de jogos de PS4 (no formato do site dlpsgame).

Abaixo está o conteúdo HTML da página de um jogo solicitado pelo usuário: "{query}".

REGRAS DE SELEÇÃO E PRIORIZAÇÃO DA VERSÃO:
1. Prioridade Máxima de Idioma: Versão que possua VOZ / ÁUDIO em Português (PT-BR ou PT).
2. Segunda Prioridade de Idioma: Se nenhuma tiver voz em português, escolha a versão que tenha LEGENDAS em Português (geralmente é a versão USA, mas se só a EUR tiver, escolha EUR).
3. Se nenhuma tiver português, escolha a versão mais completa em Inglês (preferência USA).
4. Servidor de Download: SEMPRE dê preferência absoluta para links do servidor AKIRABOX (akirabox.com ou akirabox.to). Se não houver Akirabox, selecione outro disponível (1fichier, VikingFile, etc.).
5. Atualizações (Updates): Escolha o update oficial padrão (ex: Update 1.09 oficial). Evite versões modificadas (como 720p60fps, 1080p60fps, freecam) a menos que não haja o update oficial padrão.
6. DLCs: Inclua todos os links de DLCs disponíveis para a versão escolhida.
7. Senha (Password): Procure na página por texto indicando senha (ex: "Password: DLPSGAME.COM", "Password: ..."). Se não encontrar, defina como "{default_password}".

HTML DA PÁGINA:
{html_content}
"""


def parse_game_page(html_content: str, query: str) -> SelectedGameRelease:
    """
    Usa o Gemini para analisar o HTML da página do jogo e extrair a versão ideal
    e todos os seus links de download (Base, Update, DLC).
    """
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY não configurada no arquivo .env!")

    client = genai.Client(api_key=GEMINI_API_KEY)

    prompt = PROMPT_TEMPLATE.format(
        query=query,
        default_password=DEFAULT_ARCHIVE_PASSWORD,
        html_content=html_content
    )

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=SelectedGameRelease,
            temperature=0.1
        )
    )

    result_json = json.loads(response.text)
    return SelectedGameRelease(**result_json)
