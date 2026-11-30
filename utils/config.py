"""Carregamento e validação de configurações via variáveis de ambiente."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_HISTORY_PATH = BASE_DIR / "data" / "historico.json"
DEFAULT_TEMP_AUDIO_DIR = BASE_DIR / "temp_audio"


@dataclass(frozen=True)
class AppConfig:
    """Configurações validadas para execução do pipeline NoticiasIA."""

    gemini_api_key: str = field(repr=False)
    gemini_model: str
    tts_voice: str
    green_api_url: str
    green_media_url: str
    green_id_instance: str
    green_api_token: str = field(repr=False)
    whatsapp_chat_id: str
    history_path: Path = DEFAULT_HISTORY_PATH
    temp_audio_dir: Path = DEFAULT_TEMP_AUDIO_DIR


def _get_env(name: str, default: str = "") -> str:
    """Lê uma variável de ambiente aplicando strip e fallback para default."""
    value = os.getenv(name)
    if value is None:
        return default
    stripped = value.strip()
    return stripped if stripped else default


def _validate_https_url(url: str, var_name: str) -> None:
    """Valida se a URL usa HTTPS, possui host válido e não contém espaços."""
    if any(ch.isspace() for ch in url):
        raise ValueError(f"{var_name} não pode conter espaços.")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(
            f"{var_name} deve ser uma URL HTTPS válida (ex: https://7103.api.greenapi.com)."
        )


def _validate_whatsapp_config(
    green_api_url: str,
    green_media_url: str,
    green_id_instance: str,
    green_api_token: str,
    whatsapp_chat_id: str,
) -> None:
    """Valida formato básico e segurança dos parâmetros da Green-API."""
    _validate_https_url(green_media_url, "GREEN_MEDIA_URL")
    _validate_https_url(green_api_url, "GREEN_API_URL")

    if any(ch.isspace() or ch == "/" for ch in green_id_instance):
        raise ValueError("GREEN_ID_INSTANCE contém caracteres inválidos (espaços ou '/').")

    if any(ch.isspace() or ch == "/" for ch in green_api_token):
        raise ValueError("GREEN_API_TOKEN contém caracteres inválidos (espaços ou '/').")

    if "@" not in whatsapp_chat_id or any(ch.isspace() for ch in whatsapp_chat_id):
        raise ValueError(
            "WHATSAPP_CHAT_ID deve seguir o formato da Green-API sem espaços "
            "(ex: 5511999999999@c.us ou ID_DO_GRUPO@g.us)."
        )


def load_config(require_whatsapp: bool = True) -> AppConfig:
    """Carrega variáveis do .env e valida campos obrigatórios.

    Args:
        require_whatsapp: Quando True, exige também as credenciais da Green-API.

    Raises:
        ValueError: Se alguma variável obrigatória estiver ausente, vazia ou malformada.
    """
    load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

    gemini_api_key = _get_env("GEMINI_API_KEY")
    gemini_model = _get_env("GEMINI_MODEL", "gemini-3.6-flash")
    tts_voice = _get_env("TTS_VOICE", "pt-BR-AntonioNeural")
    green_media_url = _get_env("GREEN_MEDIA_URL").rstrip("/")
    green_api_url = _get_env("GREEN_API_URL", green_media_url).rstrip("/")
    green_id_instance = _get_env("GREEN_ID_INSTANCE")
    green_api_token = _get_env("GREEN_API_TOKEN")
    whatsapp_chat_id = _get_env("WHATSAPP_CHAT_ID")

    missing: list[str] = []
    if not gemini_api_key:
        missing.append("GEMINI_API_KEY")

    if require_whatsapp:
        if not green_media_url:
            missing.append("GREEN_MEDIA_URL")
        if not green_id_instance:
            missing.append("GREEN_ID_INSTANCE")
        if not green_api_token:
            missing.append("GREEN_API_TOKEN")
        if not whatsapp_chat_id:
            missing.append("WHATSAPP_CHAT_ID")

    if missing:
        missing_str = ", ".join(missing)
        raise ValueError(
            f"Variáveis de ambiente obrigatórias não configuradas: {missing_str}. "
            "Preencha o arquivo .env (ou os GitHub Secrets) antes de executar."
        )

    if require_whatsapp:
        _validate_whatsapp_config(
            green_api_url=green_api_url,
            green_media_url=green_media_url,
            green_id_instance=green_id_instance,
            green_api_token=green_api_token,
            whatsapp_chat_id=whatsapp_chat_id,
        )

    return AppConfig(
        gemini_api_key=gemini_api_key,
        gemini_model=gemini_model,
        tts_voice=tts_voice,
        green_api_url=green_api_url,
        green_media_url=green_media_url,
        green_id_instance=green_id_instance,
        green_api_token=green_api_token,
        whatsapp_chat_id=whatsapp_chat_id,
    )
