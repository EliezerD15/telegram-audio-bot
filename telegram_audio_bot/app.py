from __future__ import annotations

import asyncio
from html import escape
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from telegram import InputFile, Update
from telegram.constants import ParseMode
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
    MAX_UPLOAD_BYTES,
    MAX_CONCURRENT_DOWNLOADS,
    validate_configuration,
)
from telegram_audio_bot.audio_processing import (
    AudioProcessingError,
    TrimmedAudio,
    parse_start_time,
    trim_audio,
)
from telegram_audio_bot.downloader import (
    DownloadError,
    DownloadProgress,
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
_TRIM_TEXT_PATTERN = re.compile(r"(?i)^r(?:\s+(.+))?$")
_LINK_MESSAGE_LIMIT = 3900
_MAX_COLLECTED_LINKS = 1000
_LINK_COLLECTIONS_KEY = "youtube_link_collections"
_AUDIO_SUFFIXES = {
    ".aac",
    ".flac",
    ".m4a",
    ".mp3",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}
_DOWNLOADS = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
_USER_LOCKS = [asyncio.Lock() for _ in range(32)]


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok\n")

    def log_message(self, format: str, *args: object) -> None:
        return


def start_health_server() -> ThreadingHTTPServer | None:
    raw_port = os.getenv("PORT")
    if not raw_port:
        logger.info("PORT no está definido; no se inicia el servidor HTTP.")
        return None

    try:
        port = int(raw_port)
    except ValueError as error:
        raise RuntimeError("PORT debe ser un número entero válido.") from error
    if not 1 <= port <= 65535:
        raise RuntimeError("PORT debe estar entre 1 y 65535.")

    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    Thread(
        target=server.serve_forever,
        name="telegram-health-server",
        daemon=True,
    ).start()
    logger.info("Servidor HTTP de salud escuchando en 0.0.0.0:%s", port)
    return server


@dataclass(frozen=True)
class AudioSource:
    file_id: str
    chat_id: int
    filename: str | None = None
    title: str | None = None
    performer: str | None = None
    duration: int | None = None
    file_size: int | None = None


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.effective_message is None:
        return
    await _reply_bold(
        update.effective_message,
        "Envíame un enlace público de YouTube y te devolveré un MP3 "
        "con portada y metadatos usando sendAudio.\n\n"
        "Calidad predeterminada: "
        f"{context.user_data.get('audio_quality', DEFAULT_QUALITY)}.\n"
        "Cámbiala con /calidad 320K, /calidad 192K o /calidad 128K.\n\n"
        "Para recortar, responde a un audio con r 0:20 o envía /r 0:20. "
        "También puedes mandar primero un audio y luego usar r 0:20.\n\n"
        "Para ordenar varios enlaces sin descargarlos, usa /link seguido "
        "de los enlaces, o envía /link para iniciar una lista. Puedes mandar "
        "los enlaces en varios mensajes y terminar con /finlink. También "
        "acepta bloques copiados con fecha y remitente; solo organiza sus enlaces."
    )


async def link_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    if message is None:
        return

    source_text = " ".join(context.args)
    if not source_text and message.reply_to_message is not None:
        replied_message = message.reply_to_message
        source_text = replied_message.text or replied_message.caption or ""

    if not source_text:
        _start_link_collection(context.user_data, message.chat_id)
        await _reply_bold(
            message,
            "Lista iniciada. Envía enlaces en uno o varios mensajes y usa "
            "/finlink para recibirlos organizados.",
        )
        return

    try:
        links = _extract_youtube_links(source_text)
        if not links:
            await _reply_bold(
                message,
                "No encontré enlaces de YouTube. Envía los enlaces y termina "
                "la lista con /finlink.",
            )
            return
        collected = _append_link_collection(
            context.user_data,
            message.chat_id,
            links,
        )
    except ValueError as error:
        await _reply_bold(message, str(error))
        return

    await _reply_bold(
        message,
        _link_collection_status(len(links), len(collected)),
    )


async def link_finish_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    if message is None:
        return

    links = _get_link_collection(context.user_data, message.chat_id)
    if links is None:
        await _reply_bold(
            message,
            "No hay una lista activa. Usa /link para iniciar una.",
        )
        return
    if not links:
        _clear_link_collection(context.user_data, message.chat_id)
        await _reply_bold(
            message,
            "La lista no tenía enlaces; no envié ningún resultado.",
        )
        return

    try:
        chunks = _group_link_messages(links)
    except ValueError as error:
        await _reply_bold(message, str(error))
        return

    for chunk in chunks:
        await _reply_bold(message, chunk)
    _clear_link_collection(context.user_data, message.chat_id)


def _extract_youtube_links(text: str) -> list[str]:
    raw_links = [
        match.rstrip(".,;!?)]}")
        for match in _URL_PATTERN.findall(text)
    ]
    if not raw_links:
        return []

    links = []
    for link in raw_links:
        try:
            links.append(validate_source_url(link))
        except ValueError as error:
            raise ValueError(
                "Todos los enlaces deben ser enlaces públicos de YouTube o youtu.be."
            ) from error
    return links


def _group_link_messages(
    links: list[str],
    limit: int = _LINK_MESSAGE_LIMIT,
) -> list[str]:
    chunks: list[str] = []
    current = ""
    for link in links:
        if len(link) > limit:
            raise ValueError("Uno de los enlaces es demasiado largo para organizarlo.")
        candidate = f"{current}, {link}" if current else link
        if current and len(candidate) > limit:
            chunks.append(current)
            current = link
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _get_link_collection(user_data, chat_id: int) -> list[str] | None:
    collections = user_data.get(_LINK_COLLECTIONS_KEY)
    if not isinstance(collections, dict):
        return None
    links = collections.get(str(chat_id))
    return links if isinstance(links, list) else None


def _start_link_collection(user_data, chat_id: int) -> list[str]:
    collections = user_data.setdefault(_LINK_COLLECTIONS_KEY, {})
    if not isinstance(collections, dict):
        collections = {}
        user_data[_LINK_COLLECTIONS_KEY] = collections
    return collections.setdefault(str(chat_id), [])


def _append_link_collection(
    user_data,
    chat_id: int,
    links: list[str],
) -> list[str]:
    collected = _start_link_collection(user_data, chat_id)
    if len(collected) + len(links) > _MAX_COLLECTED_LINKS:
        raise ValueError(
            f"La lista admite hasta {_MAX_COLLECTED_LINKS} enlaces."
        )
    collected.extend(links)
    return collected


def _clear_link_collection(user_data, chat_id: int) -> None:
    collections = user_data.get(_LINK_COLLECTIONS_KEY)
    if not isinstance(collections, dict):
        return
    collections.pop(str(chat_id), None)
    if not collections:
        user_data.pop(_LINK_COLLECTIONS_KEY, None)


def _link_collection_status(added: int, total: int) -> str:
    return (
        f"Añadí {added} enlace(s). La lista tiene {total}. "
        "Envía más enlaces o usa /finlink para terminar."
    )


async def quality_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.effective_message is None:
        return
    if not context.args:
        await _reply_bold(
            update.effective_message,
            "Calidades disponibles: 320K, 192K y 128K.\n"
            "Ejemplo: /calidad 192K"
        )
        return

    selected = context.args[0].upper()
    if selected.isdigit():
        selected += "K"
    if selected not in ALLOWED_QUALITIES:
        await _reply_bold(
            update.effective_message,
            "Calidad no válida. Usa 320K, 192K o 128K."
        )
        return

    context.user_data["audio_quality"] = selected
    await _reply_bold(
        update.effective_message,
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

    collection = _get_link_collection(context.user_data, message.chat_id)
    try:
        urls = _extract_youtube_links(message.text)
    except ValueError as error:
        await _reply_bold(message, str(error))
        return

    if collection is not None:
        if not urls:
            await _reply_bold(
                message,
                "La lista sigue activa. Envía enlaces o usa /finlink para terminar.",
            )
            return
        try:
            collected = _append_link_collection(
                context.user_data,
                message.chat_id,
                urls,
            )
        except ValueError as error:
            await _reply_bold(message, str(error))
            return
        await _reply_bold(
            message,
            _link_collection_status(len(urls), len(collected)),
        )
        return

    if len(urls) > 1:
        try:
            collected = _append_link_collection(
                context.user_data,
                message.chat_id,
                urls,
            )
        except ValueError as error:
            await _reply_bold(message, str(error))
            return
        await _reply_bold(
            message,
            _link_collection_status(len(urls), len(collected)),
        )
        return

    if not urls:
        await _reply_bold(
            message,
            "Envíame un enlace individual de YouTube para descargarlo. "
            "Para organizar varios, envíalos juntos o inicia una lista con /link.",
        )
        return
    url = urls[0]

    quality = str(context.user_data.get("audio_quality", DEFAULT_QUALITY))
    status = await _reply_bold(
        message,
        f"Consultando el enlace. Prepararé el MP3 en calidad {quality}.",
    )
    progress_state = {"last_update": 0.0, "last_text": ""}
    loop = asyncio.get_running_loop()

    async def report_progress(progress: DownloadProgress) -> None:
        progress_text = _format_progress(progress)
        now = loop.time()
        is_complete = progress.percent is not None and progress.percent >= 100
        if (
            progress_text == progress_state["last_text"]
            or (
                now - progress_state["last_update"] < 1.2
                and not is_complete
            )
        ):
            return
        progress_state["last_update"] = now
        progress_state["last_text"] = progress_text
        await _safe_edit(status, progress_text)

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
                        on_progress=report_progress,
                    )
                    sent_message = await _send_audio(
                        context.application,
                        message.chat_id,
                        result,
                    )
                    _cache_sent_audio(
                        context.user_data,
                        message.chat_id,
                        sent_message,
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


async def trim_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.effective_message is None:
        return
    await _handle_trim_request(update, context, " ".join(context.args))


async def trim_text_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    if message is None:
        return
    text = message.text or message.caption
    if text is None:
        return
    match = _TRIM_TEXT_PATTERN.fullmatch(text.strip())
    if match is not None:
        source = _audio_source_from_message(message) if message.text is None else None
        await _handle_trim_request(
            update,
            context,
            match.group(1) or "",
            source=source,
        )


async def handle_audio_upload(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    source = _audio_source_from_message(message)
    if source is None:
        return
    context.user_data["last_audio_source"] = source

    match = _TRIM_TEXT_PATTERN.fullmatch((message.caption or "").strip())
    if match is not None:
        await _handle_trim_request(
            update,
            context,
            match.group(1) or "",
            source=source,
        )
        return

    await _reply_bold(
        message,
        "Audio recibido. Responde a este mensaje con r 0:20 o envía r 0:20 "
        "para conservar el audio desde ese punto hasta el final.",
    )


async def _handle_trim_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    time_value: str,
    source: AudioSource | None = None,
) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    try:
        start_seconds = parse_start_time(time_value)
    except ValueError as error:
        await _reply_bold(message, str(error))
        return

    if source is None and message.reply_to_message is not None:
        source = _audio_source_from_message(message.reply_to_message)
    if source is None:
        cached = context.user_data.get("last_audio_source")
        if isinstance(cached, AudioSource) and cached.chat_id == message.chat_id:
            source = cached
    if source is None:
        await _reply_bold(
            message,
            "Responde a un audio con r 0:20 o envía primero un audio. "
            "También puedes recortar el último audio recibido en este chat.",
        )
        return

    status = await _reply_bold(
        message,
        f"Validando el audio para recortarlo desde {time_value}.",
    )
    user_lock = _USER_LOCKS[user.id % len(_USER_LOCKS)]
    try:
        async with user_lock:
            async with _DOWNLOADS:
                with tempfile.TemporaryDirectory(
                    prefix=f"telegram-trim-{user.id}-"
                ) as temp_dir:
                    work_dir = Path(temp_dir)
                    source_path = work_dir / _safe_source_filename(source.filename)
                    remote_file = await context.bot.get_file(source.file_id)
                    remote_size = getattr(remote_file, "file_size", None)
                    if remote_size and remote_size > MAX_UPLOAD_BYTES:
                        raise AudioProcessingError(
                            "El audio supera el límite seguro de 48 MB."
                        )
                    await remote_file.download_to_drive(custom_path=source_path)
                    if not source_path.is_file() or source_path.stat().st_size == 0:
                        raise AudioProcessingError(
                            "Telegram no entregó un archivo de audio válido."
                        )
                    if source_path.stat().st_size > MAX_UPLOAD_BYTES:
                        raise AudioProcessingError(
                            "El audio supera el límite seguro de 48 MB."
                        )

                    result = await trim_audio(
                        source_path=source_path,
                        work_dir=work_dir,
                        start_seconds=start_seconds,
                        preferred_title=(
                            source.title
                            or (
                                Path(source.filename).stem
                                if source.filename
                                else None
                            )
                        ),
                        preferred_performer=source.performer,
                    )
                    sent_message = await _send_audio(
                        context.application,
                        message.chat_id,
                        result,
                    )
                    _cache_sent_audio(
                        context.user_data,
                        message.chat_id,
                        sent_message,
                        result,
                    )
        await _safe_edit(status, "Audio recortado y enviado.")
    except ValueError as error:
        await _safe_edit(status, str(error))
    except AudioProcessingError as error:
        logger.info("No se pudo recortar un audio: %s", error)
        await _safe_edit(status, str(error))
    except (OSError, NetworkError) as error:
        logger.warning(
            "Falló una operación de red o de archivo (%s)",
            type(error).__name__,
        )
        await _safe_edit(
            status,
            "Hubo un problema al descargar o procesar el audio. Inténtalo de nuevo.",
        )
    except TelegramError as error:
        logger.warning("Telegram rechazó el audio (%s)", type(error).__name__)
        await _safe_edit(
            status,
            "Telegram no pudo obtener o enviar el audio. Inténtalo de nuevo.",
        )
    except Exception as error:
        logger.error("Error inesperado al recortar audio (%s)", type(error).__name__)
        await _safe_edit(status, "Ocurrió un error inesperado al recortar el audio.")


def _audio_source_from_message(message) -> AudioSource | None:
    audio = message.audio or message.voice
    if audio is None and message.document is not None:
        document = message.document
        suffix = Path(document.file_name or "").suffix.lower()
        mime_type = document.mime_type or ""
        if not mime_type.startswith("audio/") and suffix not in _AUDIO_SUFFIXES:
            return None
        audio = document
    if audio is None:
        return None

    return AudioSource(
        file_id=audio.file_id,
        chat_id=message.chat_id,
        filename=getattr(audio, "file_name", None),
        title=getattr(audio, "title", None),
        performer=getattr(audio, "performer", None),
        duration=getattr(audio, "duration", None),
        file_size=getattr(audio, "file_size", None),
    )


def _safe_source_filename(filename: str | None) -> str:
    suffix = Path(filename or "").suffix.lower()
    return f"source{suffix if suffix in _AUDIO_SUFFIXES else '.audio'}"


def _cache_sent_audio(user_data, chat_id: int, sent_message, result) -> None:
    if sent_message.audio is None:
        return
    user_data["last_audio_source"] = AudioSource(
        file_id=sent_message.audio.file_id,
        chat_id=chat_id,
        filename=result.filename,
        title=result.title,
        performer=result.performer,
        duration=result.duration,
        file_size=sent_message.audio.file_size,
    )


async def _send_audio(
    application: Application,
    chat_id: int,
    result: DownloadedAudio | TrimmedAudio,
):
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
                        sent_message = await application.bot.send_audio(**payload)
                else:
                    sent_message = await application.bot.send_audio(**payload)
            return sent_message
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
        await message.edit_text(
            _bold_html(text),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        logger.info("No se pudo actualizar el mensaje de estado")


async def _reply_bold(message, text: str):
    return await message.reply_text(
        _bold_html(text),
        parse_mode=ParseMode.HTML,
    )


def _bold_html(text: str) -> str:
    return f"<b>{escape(text)}</b>"


def _format_progress(progress: DownloadProgress) -> str:
    if progress.percent is None:
        marker = int(progress.downloaded_bytes / 2_000_000) % 12
        bar = _progress_bar(marker + 1, width=12)
        return (
            f"Descargando audio\n{bar}\n"
            f"{_format_megabytes(progress.downloaded_bytes)} descargados"
        )

    percent = round(progress.percent)
    filled = min(12, round(progress.percent * 12 / 100))
    bar = _progress_bar(filled, width=12)
    if percent >= 100:
        return f"Descarga completa; convirtiendo a MP3\n{bar} 100%"

    size_line = ""
    if progress.total_bytes:
        size_line = (
            f"\n{_format_megabytes(progress.downloaded_bytes)} / "
            f"{_format_megabytes(progress.total_bytes)}"
        )
    return f"Descargando audio\n{bar} {percent}%{size_line}"


def _progress_bar(filled: int, width: int) -> str:
    filled = min(width, max(0, filled))
    return f"[{'█' * filled}{'░' * (width - filled)}]"


def _format_megabytes(size_bytes: int) -> str:
    return f"{size_bytes / 1_048_576:.1f} MB"


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await start(update, context)


def build_application(token: str) -> Application:
    application = ApplicationBuilder().token(token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("ayuda", help_command))
    application.add_handler(CommandHandler("link", link_command))
    application.add_handler(CommandHandler("finlink", link_finish_command))
    application.add_handler(CommandHandler("calidad", quality_command))
    application.add_handler(CommandHandler("r", trim_command))
    application.add_handler(
        MessageHandler(filters.Regex(_TRIM_TEXT_PATTERN), trim_text_command)
    )
    application.add_handler(
        MessageHandler(
            filters.AUDIO | filters.VOICE | filters.Document.ALL,
            handle_audio_upload,
        )
    )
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
    start_health_server()
    build_application(token).run_polling(
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
