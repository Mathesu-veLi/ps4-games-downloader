import json
import re
import time
import logging
from abc import ABC, abstractmethod
from typing import List, Optional, Type, Union
from pydantic import BaseModel, Field

import config
from logger_utils import log_llm_exchange

logger = logging.getLogger(__name__)


class SelectedGameRelease(BaseModel):
    title: str = Field(description="Título da postagem/edição vencedora")
    cusa: str = Field(description="Código CUSA da versão (ex: CUSA00900 ou CUSA03173)")
    region: str = Field(description="Região (ex: USA, EUR, JPN)")
    has_portuguese_audio: bool = Field(description="Se possui áudio/voz em português")
    has_portuguese_subtitles: bool = Field(description="Se possui legendas em português")
    audio_languages: List[str] = Field(description="Lista de idiomas de áudio disponíveis")
    subtitle_languages: List[str] = Field(description="Lista de idiomas de legenda disponíveis")
    reason_for_choice: str = Field(description="Explicação detalhada do porquê essa postagem e versão venceram as outras candidatas")
    archive_password: str = Field(description="Senha para descompactar os arquivos encontrada na página (ou DLPSGAME.COM)")
    game_base_url: Optional[str] = Field(description="Link de download do jogo base (Akirabox preferencial)")
    update_title: Optional[str] = Field(description="Nome do update selecionado (ex: Update 1.09 + Free Cam + 30fps frame pacing fix)")
    reason_for_update_choice: Optional[str] = Field(description="Explicação concisa do porquê esse update específico foi escolhido para o hardware do console")
    update_url: Optional[str] = Field(description="Link de download do update ideal selecionado (Akirabox preferencial)")
    dlc_urls: List[str] = Field(default_factory=list, description="Lista de links de download das DLCs (Akirabox preferencial)")


PROMPT_TEMPLATE = """Você é um especialista em curadoria e extração de dados de páginas de download de jogos de PS4 (no formato do site dlpsgame).

O usuário pediu o jogo: "{query}".

PERFIL DO CONSOLE DE DESTINO:
- Modelo: {ps4_model} (Hardware Base / Slim)
- Firmware: {ps4_firmware}
- Jailbreak: {ps4_hen_version}

COMPARAÇÃO E ESCOLHA ENTRE MÚLTIPLAS POSTAGENS / EDIÇÕES DO MESMO JOGO:
O catálogo pode conter mais de uma postagem para o mesmo jogo (ex: "Bloodborne Complete Edition" vs "Bloodborne Game of The Year Edition").
Você deve comparar TODAS as postagens candidatas fornecidas abaixo e escolher A MELHOR POSTAGEM E VERSÃO segundo as regras:
1. Regra Fundamental de Idioma: A postagem/versão que tiver ÁUDIO / VOZ em Português (PT-BR) vence AUTOMATICAMENTE todas as outras que tiverem apenas legendas ou inglês.
   - Exemplo clássico real: "Bloodborne Complete Edition" possui a versão CUSA00900 (USA) com dublagem e legendas em PT-BR para o mercado americano, enquanto "Bloodborne Game of The Year Edition" só possui versão europeia (EUR CUSA03173) com dublagem em inglês e apenas legendas em PT. Portanto, a Complete Edition DEVE ser a escolhida!
2. Se nenhuma das postagens tiver voz em PT-BR, a que tiver LEGENDAS em Português (PT-BR) vence (preferência USA > EUR).
3. Se houver empate no idioma, escolha a edição mais completa (Complete Edition / GOTY / Deluxe > Standard).
4. Servidor de Download: SEMPRE dê preferência absoluta para links do servidor AKIRABOX (akirabox.com ou akirabox.to). Se não houver Akirabox, selecione outro disponível (1fichier, VikingFile, etc.).

AVALIAÇÃO INTELIGENTE DE ATUALIZAÇÕES (UPDATES / MODS):
O console do usuário é um {ps4_model} (hardware base com cooler e APU dimensionados para 30 FPS nos jogos pesados).
Analise todas as opções de update disponíveis na postagem vencedora:
- SE houver mods de estabilidade, frame pacing fix a 30 FPS ou correções específicas para console Base/Slim (ex: '30fps frame pacing fix', 'This is mainly for base PS4 users', 'stutter fix'): DÊ PREFERÊNCIA A ESTA OPÇÃO. No Bloodborne, por exemplo, o "Update 1.09 + Free Cam + 30fps frame pacing fix" é o ideal absoluto para PS4 Slim, corrigindo o problema histórico de frame pacing sem superaquecer o console.
- EVITE patches agressivos de 1080p60fps ou 720p60fps para o PS4 Slim em jogos pesados, pois a GPU do Slim não sustenta 60fps, causa stuttering severo (prejudicial a jogos souls/ação) e superaquece o console (esses patches foram projetados para PS4 Pro ou emuladores).
- Se os únicos updates modificados forem 60fps instáveis para Slim e não houver patch de frame pacing/estabilidade, selecione o Update oficial padrão mais recente (ex: Update 1.09 oficial).
- Explique no campo "reason_for_update_choice" o motivo da escolha desse update considerando o console {ps4_model}.

5. DLCs: Inclua todos os links de DLCs disponíveis para a versão escolhida (priorizando Akirabox).
6. Senha (Password): Procure na página por texto indicando senha (ex: "Password: DLPSGAME.COM", "Password: ..."). Se não encontrar, defina como "{default_password}".

RESPONDA OBRIGATORIAMENTE EM FORMATO JSON ESTRUTURADO COM O SEGUINTE ESQUEMA:
{{
  "title": "string",
  "cusa": "string",
  "region": "string",
  "has_portuguese_audio": boolean,
  "has_portuguese_subtitles": boolean,
  "audio_languages": ["string"],
  "subtitle_languages": ["string"],
  "reason_for_choice": "string",
  "archive_password": "string",
  "game_base_url": "string ou null",
  "update_title": "string ou null",
  "reason_for_update_choice": "string ou null",
  "update_url": "string ou null",
  "dlc_urls": ["string"]
}}

CONTEÚDO DAS POSTAGENS CANDIDATAS:
{candidates_content}
"""


def _clean_json_response(raw_text: str) -> str:
    """Remove blocos de markdown ```json ... ``` se existirem."""
    text = raw_text.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if match:
        return match.group(1).strip()
    return text


class BaseLLMProvider(ABC):
    @abstractmethod
    def generate_json(self, prompt: str) -> str:
        pass


class GeminiProvider(BaseLLMProvider):
    def __init__(self, api_key: str, model: str):
        from google import genai
        from google.genai import types
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.types = types

    def generate_json(self, prompt: str) -> str:
        response = self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=self.types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=SelectedGameRelease,
                temperature=0.1
            )
        )
        return response.text


class OpenAICompatibleProvider(BaseLLMProvider):
    def __init__(self, api_key: str, model: str, base_url: Optional[str] = None):
        from openai import OpenAI
        self.client = OpenAI(
            api_key=api_key or "local-placeholder",
            base_url=base_url or None
        )
        self.model = model

    def generate_json(self, prompt: str) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": "Você é um assistente extrator de dados JSON estrito."},
                {"role": "user", "content": prompt}
            ],
            response_format={"type": "json_object"},
            temperature=0.1
        )
        return response.choices[0].message.content


def get_provider() -> BaseLLMProvider:
    provider = config.LLM_PROVIDER
    api_key = config.LLM_API_KEY
    model = config.LLM_MODEL
    base_url = config.LLM_BASE_URL

    logger.info(f"Inicializando provedor LLM: {provider} (modelo: {model})")

    if provider == "gemini":
        if not api_key:
            raise ValueError("LLM_API_KEY / GEMINI_API_KEY não configurada no .env para o provedor Gemini!")
        return GeminiProvider(api_key=api_key, model=model)

    elif provider == "groq":
        groq_url = base_url or "https://api.groq.com/openai/v1"
        groq_model = model if model != "gemini-2.5-flash" else "llama-3.3-70b-versatile"
        return OpenAICompatibleProvider(api_key=api_key, model=groq_model, base_url=groq_url)

    elif provider == "openrouter":
        or_url = base_url or "https://openrouter.ai/api/v1"
        or_model = model if model != "gemini-2.5-flash" else "meta-llama/llama-3.3-70b-instruct:free"
        return OpenAICompatibleProvider(api_key=api_key, model=or_model, base_url=or_url)

    elif provider == "ollama":
        ollama_url = base_url or "http://localhost:11434/v1"
        ollama_model = model if model != "gemini-2.5-flash" else "qwen2.5:latest"
        return OpenAICompatibleProvider(api_key="ollama", model=ollama_model, base_url=ollama_url)

    elif provider == "deepseek":
        ds_url = base_url or "https://api.deepseek.com"
        ds_model = model if model != "gemini-2.5-flash" else "deepseek-chat"
        return OpenAICompatibleProvider(api_key=api_key, model=ds_model, base_url=ds_url)

    else:
        if not base_url:
            raise ValueError(f"Para provedores customizados, configure LLM_BASE_URL no arquivo .env!")
        return OpenAICompatibleProvider(api_key=api_key, model=model, base_url=base_url)


def parse_game_candidates(candidate_pages: List[dict], query: str) -> SelectedGameRelease:
    """
    Compara múltiplas postagens candidatas encontradas para a busca do jogo,
    avaliando títulos, edições, suporte a idiomas (voz PT-BR > legenda PT-BR)
    e selecionando a postagem e versão vencedora.
    """
    provider = get_provider()
    provider_name = config.LLM_PROVIDER
    model_name = getattr(provider, "model", config.LLM_MODEL)

    formatted_candidates = []
    for idx, page in enumerate(candidate_pages, start=1):
        formatted_candidates.append(
            f"=== POSTAGEM CANDIDATA {idx}: {page['title']} (URL: {page['url']}) ===\n"
            f"{page['content_html']}\n"
        )

    candidates_content = "\n\n".join(formatted_candidates)

    prompt = PROMPT_TEMPLATE.format(
        query=query,
        ps4_model=config.PS4_MODEL,
        ps4_firmware=config.PS4_FIRMWARE,
        ps4_hen_version=config.PS4_HEN_VERSION,
        default_password=config.DEFAULT_ARCHIVE_PASSWORD,
        candidates_content=candidates_content
    )

    logger.info(
        f"Comparando {len(candidate_pages)} postagens com {provider_name}/{model_name} "
        f"(prompt de {len(prompt)} caracteres)..."
    )

    started_at = time.monotonic()
    raw_response = provider.generate_json(prompt)
    duration_ms = (time.monotonic() - started_at) * 1000

    logger.info(
        f"Resposta da LLM recebida em {duration_ms:.0f} ms "
        f"({len(raw_response)} caracteres)."
    )
    log_llm_exchange(provider_name, model_name, prompt, raw_response, duration_ms)

    clean_json_str = _clean_json_response(raw_response)
    try:
        data = json.loads(clean_json_str)
    except json.JSONDecodeError as e:
        logger.error(f"JSON inválido retornado pela LLM: {e}\nResposta bruta:\n{raw_response}")
        raise

    return SelectedGameRelease(**data)


def parse_game_page(html_content: str, query: str) -> SelectedGameRelease:
    """Wrapper para compatibilidade com análise de página única."""
    return parse_game_candidates([{"title": "Jogo Encontrado", "url": "", "content_html": html_content}], query)
