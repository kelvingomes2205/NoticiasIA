"""Gerenciamento de histórico e deduplicação de notícias enviadas."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _normalize_text(text: str) -> str:
    """Normaliza título ou identificador para comparação tolerante a acentos e caixa."""
    decomposed = unicodedata.normalize("NFKD", text.strip().lower())
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", without_accents)).strip()


def load_history(history_path: Path) -> list[dict[str, Any]]:
    """Carrega a lista de notícias já enviadas de `data/historico.json`."""
    if not history_path.exists():
        return []

    raw = history_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Arquivo de histórico inválido (%s); iniciando lista vazia.", exc)
        return []

    if not isinstance(data, list):
        logger.warning("Estrutura inesperada em %s; esperado JSON list.", history_path)
        return []

    return [entry for entry in data if isinstance(entry, dict)]


def save_history(history: list[dict[str, Any]], history_path: Path) -> None:
    """Persiste o histórico completo no disco de forma atômica em UTF-8."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(history, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".historico_",
        suffix=".tmp",
        dir=str(history_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, history_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def get_known_titles(history: list[dict[str, Any]]) -> list[str]:
    """Retorna os títulos já registrados no histórico para orientar o curador."""
    titles: list[str] = []
    for entry in history:
        title = str(entry.get("titulo", "")).strip()
        if title:
            titles.append(title)
    return titles


def filter_new_items(items: list[Any], history: list[dict[str, Any]]) -> list[Any]:
    """Remove notícias já enviadas anteriormente ou repetidas no mesmo lote."""
    seen_ids = {
        str(entry.get("id_unico", "")).strip().lower()
        for entry in history
        if entry.get("id_unico")
    }
    seen_titles = {
        _normalize_text(str(entry.get("titulo", "")))
        for entry in history
        if entry.get("titulo")
    }

    unique_items: list[Any] = []
    for item in items:
        item_id = str(getattr(item, "id_unico", "")).strip().lower()
        item_title = _normalize_text(str(getattr(item, "titulo", "")))

        if item_id and item_id in seen_ids:
            logger.info("Notícia ignorada (id duplicado no histórico): %s", item_id)
            continue
        if item_title and item_title in seen_titles:
            logger.info("Notícia ignorada (título duplicado): %s", getattr(item, "titulo", ""))
            continue

        if item_id:
            seen_ids.add(item_id)
        if item_title:
            seen_titles.add(item_title)
        unique_items.append(item)

    return unique_items


def record_sent_item(
    item: Any,
    history_path: Path,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Registra uma notícia enviada com sucesso no arquivo de histórico."""
    history = load_history(history_path)
    entry: dict[str, Any] = {
        "id_unico": getattr(item, "id_unico", ""),
        "titulo": getattr(item, "titulo", ""),
        "fonte": getattr(item, "fonte", ""),
        "enviado_em_utc": datetime.now(timezone.utc).isoformat(),
    }
    if message_id:
        entry["id_message"] = message_id

    history.append(entry)
    save_history(history, history_path)
    return entry
