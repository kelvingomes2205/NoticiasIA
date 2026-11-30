"""Geração de áudio falado com edge-tts e conversão para OGG Opus mono via FFmpeg."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time
from pathlib import Path

import edge_tts
from edge_tts import exceptions as edge_exceptions

logger = logging.getLogger(__name__)


async def _synthesize_mp3_async(text: str, voice: str, mp3_path: Path) -> None:
    """Sintetiza texto para arquivo MP3 usando edge-tts."""
    communicate = edge_tts.Communicate(
        text=text,
        voice=voice,
        connect_timeout=15,
        receive_timeout=120,
    )
    await communicate.save(str(mp3_path))


def _synthesize_mp3_with_retry(
    text: str,
    voice: str,
    mp3_path: Path,
    max_attempts: int = 2,
) -> None:
    """Executa síntese com retentativa simples para falhas transitórias de rede/TTS."""
    for attempt in range(1, max_attempts + 1):
        try:
            asyncio.run(_synthesize_mp3_async(text=text, voice=voice, mp3_path=mp3_path))
            return
        except (edge_exceptions.EdgeTTSException, TimeoutError, OSError) as exc:
            mp3_path.unlink(missing_ok=True)
            if attempt >= max_attempts:
                raise RuntimeError(
                    f"Falha na síntese edge-tts após {max_attempts} tentativa(s): {exc}"
                ) from exc
            logger.warning(
                "Falha transitória no edge-tts (tentativa %d/%d): %s. Tentando novamente...",
                attempt,
                max_attempts,
                exc,
            )
            time.sleep(2.0)


def _convert_mp3_to_ogg_opus(mp3_path: Path, ogg_path: Path) -> None:
    """Converte MP3 para OGG Opus mono 32kbps compatível com nota de voz do WhatsApp."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "FFmpeg não encontrado no PATH do sistema. Instale o FFmpeg antes de executar."
        )

    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp3_path),
        "-c:a",
        "libopus",
        "-b:a",
        "32k",
        "-ac",
        "1",
        str(ogg_path),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        ogg_path.unlink(missing_ok=True)
        raise RuntimeError("Conversão FFmpeg excedeu o tempo limite de 120 segundos.") from exc

    if result.returncode != 0:
        ogg_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Falha ao converter áudio com FFmpeg (código {result.returncode}): "
            f"{result.stderr.strip()}"
        )


def prepare_temp_dir(temp_dir: Path) -> None:
    """Garante o diretório temporário e remove resíduos de execuções anteriores."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    for pattern in ("*.mp3", "*.ogg"):
        for leftover in temp_dir.glob(pattern):
            leftover.unlink(missing_ok=True)


def generate_voice_audio(
    text: str,
    output_stem: str,
    temp_dir: Path,
    voice: str = "pt-BR-AntonioNeural",
) -> Path:
    """Gera um arquivo .ogg Opus mono pronto para envio como áudio de voz no WhatsApp.

    Args:
        text: Roteiro falado que será sintetizado.
        output_stem: Nome base do arquivo sem extensão (ex: ``noticia_01``).
        temp_dir: Diretório temporário para geração e conversão dos áudios.
        voice: Voz neural do edge-tts.

    Returns:
        Caminho do arquivo ``.ogg`` gerado.
    """
    clean_text = text.strip()
    if not clean_text:
        raise ValueError("Texto do roteiro não pode estar vazio para síntese de áudio.")

    temp_dir.mkdir(parents=True, exist_ok=True)
    mp3_path = temp_dir / f"{output_stem}.mp3"
    ogg_path = temp_dir / f"{output_stem}.ogg"

    logger.info("Gerando áudio TTS (%s) para %s...", voice, output_stem)
    try:
        _synthesize_mp3_with_retry(text=clean_text, voice=voice, mp3_path=mp3_path)
        _convert_mp3_to_ogg_opus(mp3_path=mp3_path, ogg_path=ogg_path)
    finally:
        if mp3_path.exists():
            mp3_path.unlink(missing_ok=True)

    if not ogg_path.exists() or ogg_path.stat().st_size == 0:
        ogg_path.unlink(missing_ok=True)
        raise RuntimeError(f"Arquivo de áudio OGG não foi gerado corretamente: {ogg_path}")

    logger.info("Áudio convertido com sucesso: %s (%d bytes)", ogg_path.name, ogg_path.stat().st_size)
    return ogg_path


def cleanup_audio_file(audio_path: Path) -> None:
    """Remove um arquivo de áudio temporário após o envio."""
    try:
        if audio_path.exists():
            audio_path.unlink()
            logger.debug("Arquivo temporário removido: %s", audio_path)
    except OSError as exc:
        logger.warning("Não foi possível remover arquivo temporário %s: %s", audio_path, exc)


def cleanup_temp_dir(temp_dir: Path) -> None:
    """Remove o diretório temporário caso esteja vazio."""
    try:
        if temp_dir.exists() and not any(temp_dir.iterdir()):
            temp_dir.rmdir()
    except OSError as exc:
        logger.warning("Não foi possível remover diretório temporário %s: %s", temp_dir, exc)
