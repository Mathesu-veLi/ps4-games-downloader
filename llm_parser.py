import json
import logging
import re
import time
from abc import ABC, abstractmethod
from enum import Enum
from typing import Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

import config
from candidates import alternative_links, compact_html_for_llm, format_candidate
from logger_utils import log_event, log_llm_exchange

logger = logging.getLogger(__name__)


class SelectedGameRelease(BaseModel):
    title: str = Field(description="Title of the winning post/edition")
    cusa: str = Field(description="CUSA code of the version (e.g.: CUSA00900 or CUSA03173)")
    region: str = Field(description="Region (e.g.: USA, EUR, JPN)")
    has_preferred_audio: bool = Field(description="Whether it has audio/voice in the user's preferred language")
    has_preferred_subtitles: bool = Field(description="Whether it has subtitles in the user's preferred language")
    audio_languages: List[str] = Field(description="List of available audio languages")
    subtitle_languages: List[str] = Field(description="List of available subtitle languages")
    reason_for_choice: Optional[str] = Field(default=None, description="Explanation of why this post won (fill only when there are multiple similar versions of the same game to compare)")
    archive_password: str = Field(description="Password to unpack files found on the page (or DLPSGAME.COM)")
    game_base_url: Optional[str] = Field(description="Base game download link (Akirabox preferred)")
    update_title: Optional[str] = Field(description="Name of the selected update (e.g.: Update 1.09 + Free Cam + 30fps frame pacing fix)")
    reason_for_update_choice: Optional[str] = Field(description="Concise explanation of why this specific update was chosen for the console hardware")
    update_url: Optional[str] = Field(description="Download link of the selected ideal update (Akirabox preferred)")
    dlc_urls: List[str] = Field(default_factory=list, description="List of DLC download links (Akirabox preferred)")
    mirrors: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="Filled by the parser, not by the LLM: for each chosen link, the same file on other hosts",
    )

    def mirrors_for(self, url: str) -> List[str]:
        """The same file on other hosts, best first; empty when the post lists none."""
        return self.mirrors.get(url, [])


PROMPT_TEMPLATE = """You are an expert in curation and data extraction from PS4 game download pages (in dlpsgame.com format).

The user requested the game: "{query}".

TARGET CONSOLE PROFILE:
- Model: {ps4_model} (Base / Slim hardware)
- Firmware: {ps4_firmware}
- Jailbreak: {ps4_hen_version}

COMPARISON AND CHOICE BETWEEN MULTIPLE POSTS / EDITIONS OF THE SAME GAME:
The catalog may contain more than one post for the same game (e.g. "Bloodborne Complete Edition" vs "Bloodborne Game of The Year Edition").
You must compare ALL candidate posts provided below and choose THE BEST POST AND VERSION according to the rules:
{selection_rules}4. Download Server: ALWAYS give absolute preference to AKIRABOX server links (akirabox.com or akirabox.to). The system automatically resolves Cloudflare Turnstile verification, so Akirabox works without manual intervention. If there is no Akirabox, select another available one (1fichier, VikingFile, etc.).

INTELLIGENT UPDATE EVALUATION (UPDATES / MODS):
The user's console is a {ps4_model} (base hardware with cooler and APU sized for 30 FPS in heavy games).
Analyze all update options available in the winning post:
- IF there are stability mods, 30 FPS frame pacing fix or specific fixes for Base/Slim console (e.g. '30fps frame pacing fix', 'This is mainly for base PS4 users', 'stutter fix'): GIVE PREFERENCE TO THIS OPTION. In Bloodborne, for example, "Update 1.09 + Free Cam + 30fps frame pacing fix" is the absolute ideal for PS4 Slim, fixing the historical frame pacing problem without overheating the console.
- AVOID aggressive 1080p60fps or 720p60fps patches for PS4 Slim in heavy games, because the Slim GPU does not sustain 60fps, causes severe stuttering (harmful to souls/action games) and overheats the console (these patches were designed for PS4 Pro or emulators).
- If the only modified updates are unstable 60fps for Slim and there is no frame pacing/stability patch, select the latest official default Update (e.g. Update 1.09 official).
- ALWAYS choose the update compatible with the console firmware ({ps4_firmware}). For FW 9.00, pick "Update X (6.72+)" — NOT "Fix 5.05" (which only works on older firmware). If multiple firmware-compatible updates exist, choose the highest-numbered one.
- Explain in the field "reason_for_update_choice" the reason for choosing this update considering the {ps4_model} console and firmware {ps4_firmware}.

5. DLCs: Include all DLC links available for the chosen version (prioritizing Akirabox).
6. Password (Password): Search the page for text indicating a password (e.g. "Password: DLPSGAME.COM", "Password: ..."). If not found, leave it as an empty string.

RESPOND MANDATORILY IN STRUCTURED JSON FORMAT WITH THE FOLLOWING SCHEMA:
{{
  "title": "string",
  "cusa": "string",
  "region": "string",
  "has_preferred_audio": boolean,
  "has_preferred_subtitles": boolean,
  "audio_languages": ["string"],
  "subtitle_languages": ["string"],
  "reason_for_choice": "string or null",
  "archive_password": "string",
  "game_base_url": "string or null",
  "update_title": "string or null",
  "reason_for_update_choice": "string or null",
  "update_url": "string or null",
  "dlc_urls": ["string"]
}}

{choice_instruction}

{update_instruction}

CANDIDATE POST CONTENT:
{candidates_content}
"""


def build_selection_rules(language: str, regions: Sequence) -> str:
    """Rules 1 to 3 of the prompt (language, region and tie-break), from config."""
    names = [r.value if isinstance(r, Enum) else str(r).strip().upper() for r in regions]
    names = [n for n in names if n]
    if not names:
        raise ValueError("PREFERRED_REGIONS cannot be empty.")
    order = " > ".join(names)
    return (
        f"1. Fundamental Language Rule: The post/version that has AUDIO / VOICE in {language} "
        "wins AUTOMATICALLY over all others that have only subtitles in that language or audio in other languages.\n"
        f"   - Example: if Edition A has a {names[0]} version with dubbing and subtitles in {language} and Edition B "
        f"only has a version from another region with English dubbing and only subtitles in {language}, Edition A MUST be chosen.\n"
        f"   - Fill \"has_preferred_audio\" and \"has_preferred_subtitles\" according to the {language} language.\n"
        f"2. If none of the posts have voice in {language}, the one with SUBTITLES in {language} wins "
        f"(region preference: {order}).\n"
        "3. If there is a language tie, choose the most complete edition (Complete Edition / GOTY / Deluxe > Standard).\n"
        f"   If there is still a tie between equivalent editions, ALWAYS follow the region preference order ({order}): "
        "never choose a less preferred region when there is an equivalent version of a more preferred region "
        f"with the same or better language support ({language}).\n"
        "3.5. When language and region are equivalent, ALWAYS choose the version with the HIGHEST version number "
        f"(e.g. v1.08 beats v1.02 beats v1.01). Never pick an older version just because it appears first on the page.\n"
    )


def _clean_json_response(raw_text: str) -> str:
    """Remove markdown ```json ... ``` blocks if they exist."""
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
            # For Kilo: makes direct HTTP requests with httpx, injecting X-API-Key
            # and never sending Authorization: Bearer (the Kilo gateway rejects this header).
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
            # Direct request via httpx (no OpenAI client, no Authorization header)
            url = f"{self._base_url}/chat/completions"
            body = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": "You are a strict JSON data extraction assistant."},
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
                {"role": "system", "content": "You are a strict JSON data extraction assistant."},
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

    logger.info(f"Initializing LLM provider: {provider} (model: {model})")

    if provider == "gemini":
        if not api_key:
            raise ValueError("LLM_API_KEY / GEMINI_API_KEY not configured in .env for the Gemini provider!")
        return GeminiProvider(api_key=api_key, model=model)

    elif provider == "kilo":
        if not api_key:
            raise ValueError("LLM_API_KEY not configured in .env for the Kilo provider!")
        kilo_url = base_url or "https://ai-gateway.kilo.ai/api/v1"
        kilo_model = model if model != "gemini-2.5-flash" else "particle-ai/particle-1:free"
        # The Kilo gateway authenticates via the X-API-Key header (not Authorization: Bearer).
        # Remove Authorization from the OpenAI client and inject X-API-Key.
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
            raise ValueError("For custom providers, configure LLM_BASE_URL in the .env file!")
        return OpenAICompatibleProvider(api_key=api_key, model=model, base_url=base_url)


def _collect_mirrors(release: SelectedGameRelease, candidates_content: str) -> Dict[str, List[str]]:
    """For each link the LLM chose, the other hosts the post lists for the same item."""
    chosen = [release.game_base_url, release.update_url, *release.dlc_urls]
    mirrors: Dict[str, List[str]] = {}
    for url in chosen:
        if not url:
            continue
        alternatives = alternative_links(candidates_content, url)
        if alternatives:
            mirrors[url] = alternatives
    return mirrors


def parse_game_candidates(candidate_pages: List[dict], query: str) -> SelectedGameRelease:
    """
    Compares multiple candidate posts found for the game search,
    evaluating titles, editions, preferred language support (voice > subtitles) and region
    and selecting the winning post and version.
    """
    provider_name = config.LLM_PROVIDER

    formatted_candidates = []
    for idx, page in enumerate(candidate_pages, start=1):
        compact_html = compact_html_for_llm(page["content_html"])
        formatted = format_candidate(idx, page["title"], page["url"], compact_html)
        logger.info(
            f"Candidate {idx} ({page['url']}): HTML {len(page['content_html'])} characters "
            f"-> compacted {len(compact_html)} -> formatted {len(formatted)}"
        )
        formatted_candidates.append(formatted)

    candidates_content = "\n".join(formatted_candidates)
    log_event(f"Candidate posts sent to the LLM:\n\n{candidates_content}", section="candidates")

    # Conditional instructions to save tokens:
    # - reason_for_choice is only needed when there are multiple similar versions
    # - reason_for_update_choice is only needed for modified/custom updates
    if len(candidate_pages) > 1:
        choice_instruction = (
            'IMPORTANT: As there are MULTIPLE posts for the same game, '
            'fill "reason_for_choice" explaining why this version won over the others. '
            'If there is only ONE relevant post, leave "reason_for_choice" as null.'
        )
    else:
        choice_instruction = (
            'IMPORTANT: As there is only ONE candidate post, '
            'leave "reason_for_choice" as null (there is no comparison to make).'
        )

    update_instruction = (
        'IMPORTANT: If the chosen update is a modified/custom version '
        '(e.g. frame pacing fix, 60fps mod, debug menu), fill '
        '"reason_for_update_choice" explaining the reason. '
        'If it is the standard official update, leave "reason_for_update_choice" as null.'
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

    # Builds the list of models keeping order and removing duplicates.
    models_to_try = []
    for model_name in [config.LLM_MODEL] + config.LLM_FALLBACK_MODELS:
        if model_name and model_name not in models_to_try:
            models_to_try.append(model_name)

    logger.info(
        f"Comparing {len(candidate_pages)} posts with {provider_name} "
        f"(prompt of {len(prompt)} characters). Models: {', '.join(models_to_try)}"
    )

    last_error: Optional[Exception] = None

    for attempt, model_name in enumerate(models_to_try, start=1):
        try:
            provider = get_provider(model_name)
            actual_model = getattr(provider, "model", model_name)

            logger.info(
                f"Attempt {attempt}/{len(models_to_try)}: {provider_name}/{actual_model}..."
            )

            started_at = time.monotonic()
            raw_response = provider.generate_json(prompt)
            duration_ms = (time.monotonic() - started_at) * 1000

            logger.info(
                f"Response from {actual_model} received in {duration_ms:.0f} ms "
                f"({len(raw_response)} characters)."
            )
            log_llm_exchange(provider_name, actual_model, len(prompt), raw_response, duration_ms)

            clean_json_str = _clean_json_response(raw_response)
            data = json.loads(clean_json_str)
            release = SelectedGameRelease(**data)
            # The LLM picks one link per item; the alternatives come straight from the post.
            release.mirrors = _collect_mirrors(release, candidates_content)
            return release

        except Exception as e:
            last_error = e
            logger.error(f"Model '{model_name}' failed: {e}")
            if attempt < len(models_to_try):
                logger.warning("Trying the next fallback model...")

    if last_error is not None:
        raise last_error
    raise RuntimeError("No LLM model configured for analysis.")
