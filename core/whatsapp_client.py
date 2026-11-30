"""Cliente de integração com a Green-API para envio de áudios e textos no WhatsApp."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)


class GreenAPIClient:
    """Envia arquivos de áudio OGG e mensagens de texto via Green-API."""

    def __init__(
        self,
        media_url: str,
        id_instance: str,
        api_token: str,
        chat_id: str,
        api_url: str | None = None,
        timeout: tuple[float, float] = (10.0, 90.0),
    ) -> None:
        self.media_url = media_url.rstrip("/")
        self.api_url = (api_url or media_url).rstrip("/")
        self.id_instance = id_instance
        self.api_token = api_token
        self.chat_id = chat_id
        self.timeout = timeout

    @property
    def upload_endpoint(self) -> str:
        """Monta a URL completa do endpoint sendFileByUpload."""
        return (
            f"{self.media_url}/waInstance{self.id_instance}"
            f"/sendFileByUpload/{self.api_token}"
        )

    @property
    def send_message_endpoint(self) -> str:
        """Monta a URL completa do endpoint sendMessage."""
        return (
            f"{self.api_url}/waInstance{self.id_instance}"
            f"/sendMessage/{self.api_token}"
        )

    def _redact_secret(self, text: str) -> str:
        """Oculta o token da Green-API em logs de erro ou exceções de rede."""
        if not self.api_token:
            return text
        return text.replace(self.api_token, "***")

    def _parse_id_message(self, response: requests.Response, label: str) -> str | None:
        """Valida HTTP 200, JSON e presença de idMessage na resposta da Green-API."""
        if response.status_code != 200:
            logger.error(
                "Green-API retornou HTTP %d ao enviar %s: %s",
                response.status_code,
                label,
                self._redact_secret(response.text),
            )
            return None

        try:
            body = response.json()
        except ValueError:
            logger.error(
                "Resposta da Green-API não é JSON válido ao enviar %s: %s",
                label,
                self._redact_secret(response.text),
            )
            return None

        id_message = body.get("idMessage") if isinstance(body, dict) else None
        if not id_message:
            logger.error(
                "Resposta HTTP 200 da Green-API sem 'idMessage' ao enviar %s: %s",
                label,
                self._redact_secret(str(body)),
            )
            return None

        return str(id_message)

    def send_audio(
        self,
        ogg_path: Path,
        file_name: str | None = None,
        session: requests.Session | None = None,
    ) -> str | None:
        """Envia um único áudio .ogg via multipart/form-data e valida idMessage."""
        target_name = file_name or ogg_path.name
        if not ogg_path.is_file() or ogg_path.stat().st_size == 0:
            logger.error("Arquivo de áudio ausente ou vazio para envio: %s", ogg_path)
            return None

        payload_data = {
            "chatId": self.chat_id,
            "fileName": target_name,
        }
        requester = session or requests

        try:
            with ogg_path.open("rb") as audio_file:
                files = {
                    "file": (target_name, audio_file, "audio/ogg"),
                }
                response = requester.post(
                    self.upload_endpoint,
                    data=payload_data,
                    files=files,
                    timeout=self.timeout,
                )
        except requests.RequestException as exc:
            logger.error(
                "Erro de rede ao enviar áudio %s para Green-API: %s",
                target_name,
                self._redact_secret(str(exc)),
            )
            return None

        id_message = self._parse_id_message(response, f"áudio {target_name}")
        if id_message:
            logger.info("Áudio %s enviado com sucesso! idMessage=%s", target_name, id_message)
        return id_message

    def send_text(
        self,
        message: str,
        session: requests.Session | None = None,
    ) -> str | None:
        """Envia uma mensagem de texto via endpoint sendMessage da Green-API."""
        clean_message = message.strip()
        if not clean_message:
            logger.warning("Mensagem de texto vazia ignorada no envio.")
            return None

        payload = {
            "chatId": self.chat_id,
            "message": clean_message,
        }
        requester = session or requests

        try:
            response = requester.post(
                self.send_message_endpoint,
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error(
                "Erro de rede ao enviar texto para Green-API: %s",
                self._redact_secret(str(exc)),
            )
            return None

        id_message = self._parse_id_message(response, "texto complementar")
        if id_message:
            logger.info("Texto enviado com sucesso! idMessage=%s", id_message)
        return id_message

    def send_audio_sequence(
        self,
        deliveries: list[tuple[Any, Path, str]],
        delay_seconds: float = 4.0,
        text_delay_seconds: float = 2.0,
        on_success: Callable[[Any, Path, str], None] | None = None,
        on_after_attempt: Callable[[Any, Path], None] | None = None,
    ) -> tuple[int, int]:
        """Envia áudio + texto complementar por notícia respeitando pausas entre disparos.

        Para cada notícia:
            1. Envia o áudio ``.ogg``.
            2. Aciona ``on_success`` imediatamente após confirmação do áudio.
            3. Aguarda ``text_delay_seconds`` e envia ``item.texto_whatsapp`` (se existir).
            4. Executa ``on_after_attempt`` (ex.: remoção do arquivo temporário).
            5. Aguarda ``delay_seconds`` antes da próxima notícia.
        """
        sent_count = 0
        failed_count = 0
        total = len(deliveries)

        with requests.Session() as session:
            for idx, (item, ogg_path, file_name) in enumerate(deliveries, start=1):
                logger.info("Enviando notícia %d/%d (áudio %s)...", idx, total, file_name)
                try:
                    id_message = self.send_audio(
                        ogg_path=ogg_path,
                        file_name=file_name,
                        session=session,
                    )
                    if id_message:
                        sent_count += 1
                        if on_success is not None:
                            on_success(item, ogg_path, id_message)

                        texto_whatsapp = str(getattr(item, "texto_whatsapp", "") or "").strip()
                        if texto_whatsapp:
                            if text_delay_seconds > 0:
                                logger.info(
                                    "Aguardando %.1f segundos antes de enviar o texto...",
                                    text_delay_seconds,
                                )
                                time.sleep(text_delay_seconds)
                            text_id = self.send_text(message=texto_whatsapp, session=session)
                            if not text_id:
                                logger.warning(
                                    "Áudio de '%s' enviado e registrado no histórico, mas houve "
                                    "falha pontual no envio da mensagem de texto.",
                                    getattr(item, "titulo", file_name),
                                )
                    else:
                        failed_count += 1
                finally:
                    if on_after_attempt is not None:
                        on_after_attempt(item, ogg_path)

                if idx < total and delay_seconds > 0:
                    logger.info("Aguardando %.1f segundos antes da próxima notícia...", delay_seconds)
                    time.sleep(delay_seconds)

        return sent_count, failed_count
