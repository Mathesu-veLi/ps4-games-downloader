import json
import re
import time
import logging
from abc import ABC, abstractmethod
from typing import List, Optional, Type, Union
from bs4 import BeautifulSoup, NavigableString
from pydantic import BaseModel, Field

import config
from logger_utils import log_llm_exchange

logger = logging.getLogger(__name__)

# Elementos que nunca aportam dados úteis para a escolha da versão do jogo.
_DROP_TAGS = (
    "script", "style", "noscript", "iframe", "svg", "button", "ins", "figure",
    "form", "input", "select", "textarea",
)
# Classes/IDs que indicam blocos de comentário, rede social, sidebar, pub, navegação.
_DROP_CLASS_HINTS = (
    "wpdiscuz", "comment", "comments", "reply", "share", "social", "sidebar",
    "advert", "adsbygoogle", "breadcrumb", "author-box", "post-navigation",
    "related", "popular", "newsletter", "widget", "menu", "nav", "header",
    "footer", "search", "tag", "category",
)
# Domínios de download que valem a pena manter como links explícitos.
_DOWNLOAD_DOMAINS = (
    "akirabox.com", "akirabox.to", "1fichier.com", "vikingfile.com",
    "downloadgameps3.net", "mediafire.com", "mega.nz", "uptobox.com",
)


def compact_html_for_llm(html: str, max_chars: int = 12000) -> str:
    """
    Reduz o HTML da página do jogo ao essencial para a LLM escolher a versão:
    - Remove scripts, estilos, iframes, botões, formulários, figuras.
    - Remove blocos de comentário, redes sociais, sidebar, publicidade, navegação.
    - Converte links de download conhecidos em "label <url>"; remove o restante.
    - Extrai apenas texto visível (títulos, parágrafos, itens de lista, tabelas).
    - Trunca para max_chars, preservando as informações mais relevantes.
    """
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()

    for tag in soup.find_all(
        attrs={
            "class": lambda c: c
            and any(h in " ".join(c).lower() for h in _DROP_CLASS_HINTS)
        }
    ):
        tag.decompose()
    for tag in soup.find_all(
        id=lambda i: i and any(h in i.lower() for h in _DROP_CLASS_HINTS)
    ):
        tag.decompose()

    # Simplifica links: mantém apenas domínios de download, com URL explícita.
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = " ".join(a.get_text(" ", strip=True).split())
        is_download = href.startswith("http") and any(
            d in href for d in _DOWNLOAD_DOMAINS
        )
        if is_download and label:
            a.replace_with(NavigableString(f"{label} <{href}>"))
        elif is_download and not label:
            a.replace_with(NavigableString(f"<{href}>"))
        else:
            a.replace_with(NavigableString(label))

    parts: List[str] = []
    seen: set[str] = set()
    for el in soup.find_all(["h1", "h2", "h3", "h4", "p", "li", "td", "th"]):
        text = " ".join(el.get_text(" ", strip=True).split())
        if not text or text in seen:
            continue
        seen.add(text)
        parts.append(text)

    body = "\n".join(parts)
    if len(body) > max_chars:
        body = body[:max_chars] + "\n[...conteúdo truncado...]"

    return body.strip()


class SelectedGameRelease(BaseModel):
    title: str = Field(description="Título da postagem/edição vencedora")
    cusa: str = Field(description="Código CUSA da versão (ex: CUSA00900 ou CUSA03173)")
    region: str = Field(description="Região (ex: USA, EUR, JPN)")
    has_portuguese_audio: bool = Field(description="Se possui áudio/voz em português")
    has_portuguese_subtitles: bool = Field(description="Se possui legendas em português")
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
1. Regra Fundamental de Idioma: A postagem/versão que tiver ÁUDIO / VOZ em Português (PT-BR) vence AUTOMATICAMENTE todas as outras que tiverem apenas legendas ou inglês.
   - Exemplo clássico real: "Bloodborne Complete Edition" possui a versão CUSA00900 (USA) com dublagem e legendas em PT-BR para o mercado americano, enquanto "Bloodborne Game of The Year Edition" só possui versão europeia (EUR CUSA03173) com dublagem em inglês e apenas legendas em PT. Portanto, a Complete Edition DEVE ser a escolhida!
2. Se nenhuma das postagens tiver voz em PT-BR, a que tiver LEGENDAS em Português (PT-BR) vence (preferência USA > EUR).
3. Se houver empate no idioma, escolha a edição mais completa (Complete Edition / GOTY / Deluxe > Standard).
4. Servidor de Download: SEMPRE dê preferência absoluta para links do servidor AKIRABOX (akirabox.com ou akirabox.to). O sistema resolve automaticamente a verificação Cloudflare Turnstile, então o Akirabox funciona sem intervenção manual. Se não houver Akirabox, selecione outro disponível (1fichier, VikingFile, etc.).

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
            raise ValueError("KILO_API_KEY / LLM_API_KEY não configurada no .env para o provedor Kilo!")
        kilo_url = base_url or "https://ai-gateway.kilo.ai/api/v1"
        kilo_model = model if model != "gemini-2.5-flash" else "particle-ai/particle-1:free"
        return OpenAICompatibleProvider(api_key=api_key, model=kilo_model, base_url=kilo_url)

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
    provider_name = config.LLM_PROVIDER

    formatted_candidates = []
    for idx, page in enumerate(candidate_pages, start=1):
        compact_html = compact_html_for_llm(page["content_html"])
        logger.info(
            f"Candidato {idx}: {page['title']} -> HTML {len(page['content_html'])} "
            f"caracteres compactado para {len(compact_html)}"
        )
        formatted_candidates.append(
            f"=== POSTAGEM CANDIDATA {idx}: {page['title']} (URL: {page['url']}) ===\n"
            f"{compact_html}\n"
        )

    candidates_content = "\n\n".join(formatted_candidates)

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
        ps4_model=config.PS4_MODEL,
        ps4_firmware=config.PS4_FIRMWARE,
        ps4_hen_version=config.PS4_HEN_VERSION,
        default_password=config.DEFAULT_ARCHIVE_PASSWORD,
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
            log_llm_exchange(provider_name, actual_model, prompt, raw_response, duration_ms)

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


def parse_game_page(html_content: str, query: str) -> SelectedGameRelease:
    """Wrapper para compatibilidade com análise de página única."""
    return parse_game_candidates([{"title": "Jogo Encontrado", "url": "", "content_html": html_content}], query)
