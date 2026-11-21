from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

from telegram import InputFile, Update
from telegram.error import NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from telegram_audio_bot.config import (
    ALLOWED_QUALITIES,
    DEFAULT_QUALITY,
    MAX_CONCURRENT_DOWNLOADS,
    validate_configuration,
)
from telegram_audio_bot.downloader import (
    DownloadError,
    DownloadTimeout,
    DownloadedAudio,
    download_audio,
)
from telegram_audio_bot.metadata import validate_source_url


logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("telegram_audio_bot")

_URL_PATTERN = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_DOWNLOADS = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
_USER_LOCKS = [asyncio.Lock() for _ in range(32)]


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.effective_message is None:
        return
    await update.effective_message.reply_text(
        "Envíame un enlace público de YouTube y te devolveré un MP3 "
        "con portada y metadatos usando sendAudio.\n\n"
        "Calidad predeterminada: "
        f"{context.user_data.get('audio_quality', DEFAULT_QUALITY)}.\n"
        "Cámbiala con /calidad 320K, /calidad 192K o /calidad 128K."
    )


async def quality_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.effective_message is None:
        return
    if not context.args:
        await update.effective_message.reply_text(
            "Calidades disponibles: 320K, 192K y 128K.\n"
            "Ejemplo: /calidad 192K"
        )
        return

    selected = context.args[0].upper()
    if selected.isdigit():
        selected += "K"
    if selected not in ALLOWED_QUALITIES:
        await update.effective_message.reply_text(
            "Calidad no válida. Usa 320K, 192K o 128K."
        )
        return

    context.user_data["audio_quality"] = selected
    await update.effective_message.reply_text(
        f"Calidad guardada para tus próximas descargas: {selected}."
    )


async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or message.text is None:
        return

    urls = [match.rstrip(".,;!?)]}") for match in _URL_PATTERN.findall(message.text)]
    if len(urls) != 1:
        await message.reply_text(
            "Envíame un solo enlace de YouTube en cada mensaje."
        )
        return
    try:
        url = validate_source_url(urls[0])
    except ValueError as error:
        await message.reply_text(str(error))
        return

    quality = str(context.user_data.get("audio_quality", DEFAULT_QUALITY))
    status = await message.reply_text(
        f"Preparando el MP3 en calidad {quality}. Puede tardar unos minutos."
    )

    user_lock = _USER_LOCKS[user.id % len(_USER_LOCKS)]
    try:
        async with user_lock:
            async with _DOWNLOADS:
                with tempfile.TemporaryDirectory(
                    prefix="telegram-audio-"
                ) as temp_dir:
                    result = await download_audio(
                        url=url,
                        quality=quality,
                        work_dir=Path(temp_dir),
                    )
                    await _send_audio(
                        context.application,
                        message.chat_id,
                        result,
                    )
        if result.thumbnail_path is None:
            await _safe_edit(
                status,
                "Audio enviado. El origen no proporcionó una portada compatible.",
            )
        else:
            await _safe_edit(status, "Audio enviado.")
    except DownloadTimeout:
        logger.warning("Una descarga excedió el tiempo permitido")
        await _safe_edit(
            status,
            "La descarga tardó demasiado. Inténtalo de nuevo más tarde.",
        )
    except DownloadError as error:
        logger.info("No se pudo completar una descarga: %s", error)
        await _safe_edit(status, str(error))
    except (OSError, NetworkError) as error:
        logger.warning("Falló una operación de red o de archivo (%s)", type(error).__name__)
        await _safe_edit(
            status,
            "Hubo un problema de red o de almacenamiento. Inténtalo de nuevo.",
        )
    except TelegramError as error:
        logger.warning("Telegram rechazó el envío (%s)", type(error).__name__)
        await _safe_edit(
            status,
            "Telegram no pudo enviar el audio. Inténtalo de nuevo más tarde.",
        )
    except Exception as error:
        logger.error("Error inesperado al procesar audio (%s)", type(error).__name__)
        await _safe_edit(
            status,
            "Ocurrió un error inesperado al procesar el enlace.",
        )


async def _send_audio(
    application: Application,
    chat_id: int,
    result: DownloadedAudio,
) -> None:
    attempts = 0
    while True:
        attempts += 1
        try:
            with result.audio_path.open("rb") as audio_file:
                payload: dict[str, object] = {
                    "chat_id": chat_id,
                    "audio": InputFile(audio_file, filename=result.filename),
                    "title": result.title,
                }
                if result.performer:
                    payload["performer"] = result.performer
                if result.duration:
                    payload["duration"] = result.duration

                if result.thumbnail_path and result.thumbnail_path.is_file():
                    with result.thumbnail_path.open("rb") as thumbnail_file:
                        payload["thumbnail"] = InputFile(
                            thumbnail_file,
                            filename="cover.jpg",
                        )
                        await application.bot.send_audio(**payload)
                else:
                    await application.bot.send_audio(**payload)
            return
        except RetryAfter as error:
            if attempts >= 2:
                raise
            retry_seconds = error.retry_after
            if isinstance(retry_seconds, timedelta):
                retry_seconds = retry_seconds.total_seconds()
            delay = float(retry_seconds)
            if delay > 30:
                raise
            await asyncio.sleep(delay + 1)


async def _safe_edit(message, text: str) -> None:
    try:
        await message.edit_text(text)
    except TelegramError:
        logger.info("No se pudo actualizar el mensaje de estado")


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await start(update, context)


def build_application(token: str) -> Application:
    application = ApplicationBuilder().token(token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("ayuda", help_command))
    application.add_handler(CommandHandler("calidad", quality_command))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )
    return application


def main() -> None:
    token = validate_configuration()
    if shutil.which("ffmpeg") is None:
        raise SystemExit(
            "No se encontró ffmpeg. Instálalo o usa la imagen Docker incluida."
        )
    logger.info("Bot iniciado; calidad predeterminada: %s", DEFAULT_QUALITY)
    build_application(token).run_polling(
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
