import json
import logging
import re
import time
from abc import ABC, abstractmethod
from enum import Enum
from typing import List, Optional, Sequence

from pydantic import BaseModel, Field

import config
from candidates import compact_html_for_llm, format_candidate
from logger_utils import log_event, log_llm_exchange

logger = logging.getLogger(__name__)


class SelectedGameRelease(BaseModel):
    title: str = Field(description="Título da postagem/edição vencedora")
    cusa: str = Field(description="Código CUSA da versão (ex: CUSA00900 ou CUSA03173)")
    region: str = Field(description="Região (ex: USA, EUR, JPN)")
    has_preferred_audio: bool = Field(description="Se possui áudio/voz no idioma preferido do usuário")
    has_preferred_subtitles: bool = Field(description="Se possui legendas no idioma preferido do usuário")
    audio_languages: List[str] = Field(description="Lista de idiomas de áudio disponíveis")
    subtitle_languages: List[str] = Field(description="Lista de idiomas de legenda disponíveis")
    reason_for_choice: Optional[str] = Field(default=None, description="Explicação do porquê essa postagem venceu (preencher só quando há múltiplas versões semelhantes do mesmo jogo para comparar)")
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
{selection_rules}4. Servidor de Download: SEMPRE dê preferência absoluta para links do servidor AKIRABOX (akirabox.com ou akirabox.to). O sistema resolve automaticamente a verificação Cloudflare Turnstile, então o Akirabox funciona sem intervenção manual. Se não houver Akirabox, selecione outro disponível (1fichier, VikingFile, etc.).

AVALIAÇÃO INTELIGENTE DE ATUALIZAÇÕES (UPDATES / MODS):
O console do usuário é um {ps4_model} (hardware base com cooler e APU dimensionados para 30 FPS nos jogos pesados).
Analise todas as opções de update disponíveis na postagem vencedora:
- SE houver mods de estabilidade, frame pacing fix a 30 FPS ou correções específicas para console Base/Slim (ex: '30fps frame pacing fix', 'This is mainly for base PS4 users', 'stutter fix'): DÊ PREFERÊNCIA A ESTA OPÇÃO. No Bloodborne, por exemplo, o "Update 1.09 + Free Cam + 30fps frame pacing fix" é o ideal absoluto para PS4 Slim, corrigindo o problema histórico de frame pacing sem superaquecer o console.
- EVITE patches agressivos de 1080p60fps ou 720p60fps para o PS4 Slim em jogos pesados, pois a GPU do Slim não sustenta 60fps, causa stuttering severo (prejudicial a jogos souls/ação) e superaquece o console (esses patches foram projetados para PS4 Pro ou emuladores).
- Se os únicos updates modificados forem 60fps instáveis para Slim e não houver patch de frame pacing/estabilidade, selecione o Update oficial padrão mais recente (ex: Update 1.09 oficial).
- Explique no campo "reason_for_update_choice" o motivo da escolha desse update considerando o console {ps4_model}.

5. DLCs: Inclua todos os links de DLCs disponíveis para a versão escolhida (priorizando Akirabox).
6. Senha (Password): Procure na página por texto indicando senha (ex: "Password: DLPSGAME.COM", "Password: ..."). Se não encontrar, deixe como string vazia.

RESPONDA OBRIGATORIAMENTE EM FORMATO JSON ESTRUTURADO COM O SEGUINTE ESQUEMA:
{{
  "title": "string",
  "cusa": "string",
  "region": "string",
  "has_preferred_audio": boolean,
  "has_preferred_subtitles": boolean,
  "audio_languages": ["string"],
  "subtitle_languages": ["string"],
  "reason_for_choice": "string ou null",
  "archive_password": "string",
  "game_base_url": "string ou null",
  "update_title": "string ou null",
  "reason_for_update_choice": "string ou null",
  "update_url": "string ou null",
  "dlc_urls": ["string"]
}}

{choice_instruction}

{update_instruction}

CONTEÚDO DAS POSTAGENS CANDIDATAS:
{candidates_content}
"""


def build_selection_rules(language: str, regions: Sequence) -> str:
    """Regras 1 a 3 do prompt (idioma, região e desempate), a partir do config."""
    names = [r.value if isinstance(r, Enum) else str(r).strip().upper() for r in regions]
    names = [n for n in names if n]
    if not names:
        raise ValueError("PREFERRED_REGIONS não pode ser vazio.")
    order = " > ".join(names)
    return (
        f"1. Regra Fundamental de Idioma: A postagem/versão que tiver ÁUDIO / VOZ em {language} "
        "vence AUTOMATICAMENTE todas as outras que tiverem apenas legendas nesse idioma ou áudio em outros idiomas.\n"
        f"   - Exemplo: se a Edição A tem uma versão {names[0]} com dublagem e legendas em {language} e a Edição B "
        f"só tem versão de outra região com dublagem em inglês e apenas legendas em {language}, a Edição A DEVE ser a escolhida.\n"
        f"   - Preencha \"has_preferred_audio\" e \"has_preferred_subtitles\" conforme o idioma {language}.\n"
        f"2. Se nenhuma das postagens tiver voz em {language}, a que tiver LEGENDAS em {language} vence "
        f"(preferência de região: {order}).\n"
        "3. Se houver empate no idioma, escolha a edição mais completa (Complete Edition / GOTY / Deluxe > Standard).\n"
        f"   Se ainda houver empate entre edições equivalentes, siga SEMPRE a ordem de preferência de região ({order}): "
        "nunca escolha uma região menos preferida quando houver uma versão equivalente de região mais preferida "
        f"com o mesmo ou melhor suporte ao idioma ({language}).\n"
    )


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
    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: Optional[str] = None,
        default_headers: Optional[dict] = None,
        strip_auth: bool = False,
        auth_header_name: Optional[str] = None,
        auth_header_value: Optional[str] = None,
    ):
        import httpx
        from openai import OpenAI

        self._strip_auth = strip_auth
        self._base_url = base_url or None

        if strip_auth:
            # Para o Kilo: faz requisições HTTP diretas com httpx, injetando X-API-Key
            # e nunca enviando Authorization: Bearer (o gateway Kilo rejeita esse header).
            self._http_client = httpx.Client(
                headers={auth_header_name: auth_header_value, "Content-Type": "application/json"},
                timeout=60.0,
            )
            self.client = None
        else:
            self.client = OpenAI(
                api_key=api_key or "local-placeholder",
                base_url=base_url or None,
                default_headers=default_headers or {},
            )
            self._http_client = None
        self.model = model

    def generate_json(self, prompt: str) -> str:
        if self._strip_auth:
            # Requisição direta via httpx (sem cliente OpenAI, sem Authorization header)
            url = f"{self._base_url}/chat/completions"
            body = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": "Você é um assistente extrator de dados JSON estrito."},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.1,
            }
            resp = self._http_client.post(url, json=body, timeout=60.0)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]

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


def get_provider(model_override: Optional[str] = None) -> BaseLLMProvider:
    provider = config.LLM_PROVIDER
    api_key = config.LLM_API_KEY
    model = model_override or config.LLM_MODEL
    base_url = config.LLM_BASE_URL

    logger.info(f"Inicializando provedor LLM: {provider} (modelo: {model})")

    if provider == "gemini":
        if not api_key:
            raise ValueError("LLM_API_KEY / GEMINI_API_KEY não configurada no .env para o provedor Gemini!")
        return GeminiProvider(api_key=api_key, model=model)

    elif provider == "kilo":
        if not api_key:
            raise ValueError("LLM_API_KEY não configurada no .env para o provedor Kilo!")
        kilo_url = base_url or "https://ai-gateway.kilo.ai/api/v1"
        kilo_model = model if model != "gemini-2.5-flash" else "particle-ai/particle-1:free"
        # O gateway Kilo autentica via header X-API-Key (não Authorization: Bearer).
        # Remove o Authorization do cliente OpenAI e injeta X-API-Key.
        return OpenAICompatibleProvider(
            api_key="placeholder",
            model=kilo_model,
            base_url=kilo_url,
            strip_auth=True,
            auth_header_name="X-API-Key",
            auth_header_value=api_key,
        )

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
            raise ValueError("Para provedores customizados, configure LLM_BASE_URL no arquivo .env!")
        return OpenAICompatibleProvider(api_key=api_key, model=model, base_url=base_url)


def parse_game_candidates(candidate_pages: List[dict], query: str) -> SelectedGameRelease:
    """
    Compara múltiplas postagens candidatas encontradas para a busca do jogo,
    avaliando títulos, edições, suporte ao idioma preferido (voz > legenda) e região
    e selecionando a postagem e versão vencedora.
    """
    provider_name = config.LLM_PROVIDER

    formatted_candidates = []
    for idx, page in enumerate(candidate_pages, start=1):
        compact_html = compact_html_for_llm(page["content_html"])
        formatted = format_candidate(idx, page["title"], page["url"], compact_html)
        logger.info(
            f"Candidato {idx} ({page['url']}): HTML {len(page['content_html'])} caracteres "
            f"-> compactado {len(compact_html)} -> formatado {len(formatted)}"
        )
        formatted_candidates.append(formatted)

    candidates_content = "\n".join(formatted_candidates)
    log_event(f"Postagens candidatas enviadas à LLM:\n\n{candidates_content}", section="candidatos")

    # Instruções condicionais para economizar tokens:
    # - reason_for_choice só é necessário quando há múltiplas versões semelhantes
    # - reason_for_update_choice só é necessário para updates modificados/customizados
    if len(candidate_pages) > 1:
        choice_instruction = (
            'IMPORTANTE: Como há MÚLTIPLAS postagens para o mesmo jogo, '
            'preencha "reason_for_choice" explicando por que esta versão venceu as outras. '
            'Se houver apenas UMA postagem relevante, deixe "reason_for_choice" como null.'
        )
    else:
        choice_instruction = (
            'IMPORTANTE: Como há apenas UMA postagem candidata, '
            'deixe "reason_for_choice" como null (não há comparação a fazer).'
        )

    update_instruction = (
        'IMPORTANTE: Se o update escolhido for uma versão modificada/customizada '
        '(ex: frame pacing fix, 60fps mod, debug menu), preencha '
        '"reason_for_update_choice" explicando o motivo. '
        'Se for o update oficial padrão, deixe "reason_for_update_choice" como null.'
    )

    prompt = PROMPT_TEMPLATE.format(
        query=query,
        ps4_model=config.PS4_MODEL.value,
        ps4_firmware=config.PS4_FIRMWARE,
        ps4_hen_version=config.PS4_HEN_VERSION,
        selection_rules=build_selection_rules(config.PREFERRED_LANGUAGE, config.PREFERRED_REGIONS),
        candidates_content=candidates_content,
        choice_instruction=choice_instruction,
        update_instruction=update_instruction,
    )

    # Monta a lista de modelos mantendo a ordem e removendo duplicatas.
    models_to_try = []
    for model_name in [config.LLM_MODEL] + config.LLM_FALLBACK_MODELS:
        if model_name and model_name not in models_to_try:
            models_to_try.append(model_name)

    logger.info(
        f"Comparando {len(candidate_pages)} postagens com {provider_name} "
        f"(prompt de {len(prompt)} caracteres). Modelos: {', '.join(models_to_try)}"
    )

    last_error: Optional[Exception] = None

    for attempt, model_name in enumerate(models_to_try, start=1):
        try:
            provider = get_provider(model_name)
            actual_model = getattr(provider, "model", model_name)

            logger.info(
                f"Tentativa {attempt}/{len(models_to_try)}: {provider_name}/{actual_model}..."
            )

            started_at = time.monotonic()
            raw_response = provider.generate_json(prompt)
            duration_ms = (time.monotonic() - started_at) * 1000

            logger.info(
                f"Resposta de {actual_model} recebida em {duration_ms:.0f} ms "
                f"({len(raw_response)} caracteres)."
            )
            log_llm_exchange(provider_name, actual_model, len(prompt), raw_response, duration_ms)

            clean_json_str = _clean_json_response(raw_response)
            data = json.loads(clean_json_str)
            return SelectedGameRelease(**data)

        except Exception as e:
            last_error = e
            logger.error(f"Modelo '{model_name}' falhou: {e}")
            if attempt < len(models_to_try):
                logger.warning("Tentando o próximo modelo de fallback...")

    if last_error is not None:
        raise last_error
    raise RuntimeError("Nenhum modelo LLM configurado para análise.")
