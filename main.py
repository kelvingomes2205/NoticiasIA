"""Orquestrador principal do NoticiasIA."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from core.audio_generator import (
    cleanup_audio_file,
    cleanup_temp_dir,
    generate_voice_audio,
    prepare_temp_dir,
)
from core.news_curator import NewsCurator, NoticiaItem
from core.whatsapp_client import GreenAPIClient
from utils.config import load_config
from utils.history_manager import (
    filter_new_items,
    get_known_titles,
    load_history,
    record_sent_item,
)


def configure_logging() -> None:
    """Configura logging estruturado para saída padrão."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Interpreta argumentos de linha de comando."""
    parser = argparse.ArgumentParser(
        description="NoticiasIA: curadoria diária de notícias de IA em áudio no WhatsApp."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limita a quantidade máxima de notícias/áudios gerados e enviados nesta execução.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Gera roteiros e áudios .ogg localmente em temp_audio/ sem enviar no WhatsApp nem gravar histórico.",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit deve ser um número inteiro maior que zero.")
    return args


def _print_dry_run_summary(deliveries: list[tuple[NoticiaItem, Path, str]]) -> None:
    """Exibe no terminal os roteiros, textos formatados e áudios gerados em --dry-run."""
    print("\n=== MODO DRY-RUN (nenhum áudio ou texto enviado ao WhatsApp) ===")
    for idx, (item, ogg_path, file_name) in enumerate(deliveries, start=1):
        print(f"\n[{idx}/{len(deliveries)}] {item.titulo}")
        print(f"ID:      {item.id_unico}")
        print(f"Fonte:   {item.fonte}")
        print(f"Arquivo: {ogg_path} ({file_name})")
        print(f"Roteiro:\n{item.roteiro_falado}")
        print(f"\nTexto WhatsApp:\n{item.texto_whatsapp}")
    print("\n================================================================\n")


def main(argv: list[str] | None = None) -> int:
    """Executa o fluxo completo: curadoria -> deduplicação -> TTS/OGG -> envio Green-API."""
    configure_logging()
    logger = logging.getLogger("main")
    args = parse_args(argv)

    try:
        config = load_config(require_whatsapp=not args.dry_run)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    history = load_history(config.history_path)
    known_titles = get_known_titles(history)
    logger.info("Histórico carregado com %d notícia(s) registrada(s).", len(history))

    target_count = args.limit if args.limit is not None else 5
    curator = NewsCurator(api_key=config.gemini_api_key, model=config.gemini_model)

    try:
        curated_items = curator.curate_daily_news(
            known_titles=known_titles,
            target_count=target_count,
        )
    except Exception as exc:
        logger.exception("Erro na etapa de curadoria com Gemini: %s", exc)
        return 1

    new_items = filter_new_items(curated_items, history)
    if args.limit is not None:
        new_items = new_items[: args.limit]

    if not new_items:
        logger.info("Nenhuma notícia inédita encontrada para hoje. Encerrando.")
        return 0

    logger.info("%d notícia(s) selecionada(s) para geração de áudio.", len(new_items))
    prepare_temp_dir(config.temp_audio_dir)

    deliveries: list[tuple[NoticiaItem, Path, str]] = []
    for idx, item in enumerate(new_items, start=1):
        stem = f"noticia_{idx:02d}"
        file_name = f"{stem}.ogg"
        try:
            ogg_path = generate_voice_audio(
                text=item.roteiro_falado,
                output_stem=stem,
                temp_dir=config.temp_audio_dir,
                voice=config.tts_voice,
            )
            deliveries.append((item, ogg_path, file_name))
        except Exception as exc:
            logger.error("Falha ao gerar áudio para '%s': %s", item.titulo, exc)

    if not deliveries:
        logger.error("Nenhum áudio foi gerado com sucesso.")
        cleanup_temp_dir(config.temp_audio_dir)
        return 1

    if args.dry_run:
        _print_dry_run_summary(deliveries)
        logger.info("Dry-run finalizado com %d áudio(s) salvo(s) em %s.", len(deliveries), config.temp_audio_dir)
        return 0

    whatsapp = GreenAPIClient(
        media_url=config.green_media_url,
        api_url=config.green_api_url,
        id_instance=config.green_id_instance,
        api_token=config.green_api_token,
        chat_id=config.whatsapp_chat_id,
    )

    def _handle_success(item: NoticiaItem, _ogg_path: Path, id_message: str) -> None:
        record_sent_item(item=item, history_path=config.history_path, message_id=id_message)
        logger.info("Histórico atualizado para '%s'.", item.titulo)

    def _handle_cleanup(_item: NoticiaItem, ogg_path: Path) -> None:
        cleanup_audio_file(ogg_path)

    sent_count, failed_count = whatsapp.send_audio_sequence(
        deliveries=deliveries,
        delay_seconds=4.0,
        text_delay_seconds=2.0,
        on_success=_handle_success,
        on_after_attempt=_handle_cleanup,
    )
    cleanup_temp_dir(config.temp_audio_dir)

    logger.info(
        "Execução finalizada: %d enviado(s) com sucesso, %d falha(s).",
        sent_count,
        failed_count,
    )
    return 1 if failed_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
