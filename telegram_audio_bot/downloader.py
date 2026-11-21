from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from PIL import Image, ImageOps, UnidentifiedImageError

from telegram_audio_bot.audio_processing import (
    AudioProcessingError,
    embed_cover_art,
    set_invisible_album_tag,
)
from telegram_audio_bot.config import DOWNLOAD_TIMEOUT_SECONDS, MAX_UPLOAD_BYTES
from telegram_audio_bot.metadata import clean_mp3_filename, resolve_artist_title


logger = logging.getLogger(__name__)


class DownloadError(RuntimeError):
    """A download, conversion, or output-validation failure."""


class DownloadTimeout(DownloadError):
    """yt-dlp did not finish within the configured time limit."""


@dataclass(frozen=True)
class DownloadProgress:
    percent: float | None
    downloaded_bytes: int
    total_bytes: int | None


@dataclass(frozen=True)
class DownloadedAudio:
    audio_path: Path
    thumbnail_path: Path | None
    filename: str
    title: str
    performer: str | None
    duration: int | None


async def download_audio(
    url: str,
    quality: str,
    work_dir: Path,
    on_progress: Callable[[DownloadProgress], Awaitable[None]] | None = None,
) -> DownloadedAudio:
    work_dir.mkdir(parents=True, exist_ok=True)
    info = await _read_video_info(url)
    if info.get("_type") == "playlist" or info.get("entries"):
        raise DownloadError("Envía un enlace a una sola pista, no a una lista.")

    title, performer = resolve_artist_title(info)
    duration = _positive_integer(info.get("duration"))
    _check_estimated_size(duration, quality)

    output_template = str(work_dir / "%(id)s.%(ext)s")
    output = await _run_ytdlp(
        [
            "--ignore-config",
            "--no-warnings",
            "--no-playlist",
            "--socket-timeout",
            "20",
            "--retries",
            "2",
            "--fragment-retries",
            "2",
            "--max-filesize",
            "200M",
            "--progress",
            "--newline",
            "--progress-delta",
            "1",
            "--progress-template",
            (
                "download:TG_PROGRESS|%(progress._percent)s|"
                "%(progress._downloaded_bytes)s|%(progress._total_bytes)s|"
                "%(progress._total_bytes_estimate)s"
            ),
            "-x",
            "--audio-format",
            "mp3",
            "--audio-quality",
            quality,
            "--embed-thumbnail",
            "--add-metadata",
            "--write-all-thumbnails",
            "-o",
            output_template,
            "--print",
            "after_move:filepath",
            url,
        ],
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
        on_progress=on_progress,
    )

    audio_path = _resolve_final_path(output, work_dir)
    if audio_path.suffix.lower() != ".mp3" or not audio_path.is_file():
        raise DownloadError("yt-dlp no generó el MP3 esperado.")
    if audio_path.stat().st_size == 0:
        raise DownloadError("El archivo de audio quedó vacío.")
    best_cover = _select_best_thumbnail(work_dir, audio_path)
    if best_cover is not None:
        try:
            await embed_cover_art(audio_path, best_cover)
        except AudioProcessingError as error:
            raise DownloadError(str(error)) from error
    try:
        await set_invisible_album_tag(audio_path)
    except AudioProcessingError as error:
        raise DownloadError(str(error)) from error
    if audio_path.stat().st_size > MAX_UPLOAD_BYTES:
        raise DownloadError(
            "El MP3 supera el límite seguro de envío de Telegram (48 MB)."
        )

    thumbnail_path = _make_telegram_thumbnail(work_dir, audio_path)
    filename = clean_mp3_filename(title, performer)
    final_path = work_dir / filename
    if final_path != audio_path:
        audio_path.replace(final_path)

    return DownloadedAudio(
        audio_path=final_path,
        thumbnail_path=thumbnail_path,
        filename=filename,
        title=title,
        performer=performer,
        duration=duration,
    )


async def _read_video_info(url: str) -> dict[str, object]:
    output = await _run_ytdlp(
        [
            "--ignore-config",
            "--no-warnings",
            "--no-playlist",
            "--socket-timeout",
            "20",
            "--retries",
            "2",
            "--dump-single-json",
            url,
        ],
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
    )
    try:
        info = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise DownloadError("No pude leer los metadatos del enlace.") from error
    if not isinstance(info, dict):
        raise DownloadError("El enlace no devolvió metadatos válidos.")
    return info


async def _run_ytdlp(
    arguments: list[str],
    timeout: int,
    on_progress: Callable[[DownloadProgress], Awaitable[None]] | None = None,
) -> str:
    if shutil.which("ffmpeg") is None:
        raise DownloadError("ffmpeg no está instalado en el sistema.")

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "yt_dlp",
        *arguments,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    stdout_task = asyncio.create_task(process.stdout.read())
    stderr_task = asyncio.create_task(
        _consume_stderr(process.stderr, on_progress)
    )
    stream_tasks = (stdout_task, stderr_task)
    try:
        stdout, _ = await asyncio.wait_for(
            asyncio.gather(*stream_tasks),
            timeout=timeout,
        )
        await process.wait()
    except asyncio.TimeoutError as error:
        await _terminate_process_group(process)
        await _cancel_stream_tasks(stream_tasks)
        raise DownloadTimeout(
            "La descarga excedió el tiempo máximo permitido."
        ) from error
    except asyncio.CancelledError:
        await _terminate_process_group(process)
        await _cancel_stream_tasks(stream_tasks)
        raise
    except Exception:
        await _terminate_process_group(process)
        await _cancel_stream_tasks(stream_tasks)
        raise

    if process.returncode != 0:
        logger.warning("yt-dlp finalizó con código %s", process.returncode)
        raise DownloadError("yt-dlp no pudo descargar o convertir el enlace.")
    try:
        return stdout.decode("utf-8").strip()
    except UnicodeDecodeError as error:
        raise DownloadError("yt-dlp devolvió una salida no válida.") from error


async def _consume_stderr(
    stream: asyncio.StreamReader,
    on_progress: Callable[[DownloadProgress], Awaitable[None]] | None,
) -> None:
    while line := await stream.readline():
        if on_progress is None:
            continue
        progress = _parse_progress_line(line)
        if progress is not None:
            await on_progress(progress)


def _parse_progress_line(line: bytes) -> DownloadProgress | None:
    text = line.decode("utf-8", errors="replace").strip()
    if not text.startswith("TG_PROGRESS|"):
        return None
    fields = text.split("|")
    if len(fields) != 5:
        return None

    percent = _float_or_none(fields[1])
    downloaded = _int_or_none(fields[2]) or 0
    total = _int_or_none(fields[3]) or _int_or_none(fields[4])
    if percent is None and total:
        percent = downloaded * 100 / total
    if percent is not None:
        percent = min(100.0, max(0.0, percent))
    return DownloadProgress(
        percent=percent,
        downloaded_bytes=downloaded,
        total_bytes=total,
    )


async def _cancel_stream_tasks(tasks: tuple[asyncio.Task, ...]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _float_or_none(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: str) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


async def _terminate_process_group(
    process: asyncio.subprocess.Process,
) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()


def _resolve_final_path(output: str, work_dir: Path) -> Path:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        raise DownloadError("yt-dlp no indicó la ruta del archivo final.")

    base = work_dir.resolve()
    candidate = Path(lines[-1])
    if not candidate.is_absolute():
        candidate = base / candidate
    resolved = candidate.resolve()
    if resolved != base and base not in resolved.parents:
        raise DownloadError("La ruta final de yt-dlp no es segura.")
    return resolved


def _select_best_thumbnail(
    work_dir: Path,
    audio_path: Path,
) -> Path | None:
    candidates = (
        path
        for path in work_dir.iterdir()
        if path.is_file()
        and path != audio_path
        and path.name != "telegram-thumbnail.jpg"
        and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    )
    ranked: list[tuple[int, int, int, Path]] = []
    for path in candidates:
        try:
            with Image.open(path) as image:
                width, height = image.size
            ranked.append(
                (width * height, min(width, height), path.stat().st_size, path)
            )
        except (OSError, UnidentifiedImageError):
            logger.info("Se omitió una miniatura ilegible: %s", path.name)
    if not ranked:
        return None
    return max(ranked, key=lambda candidate: candidate[:3])[3]


def _make_telegram_thumbnail(
    work_dir: Path,
    audio_path: Path,
) -> Path | None:
    source = _select_best_thumbnail(work_dir, audio_path)
    if source is None:
        return None

    destination = work_dir / "telegram-thumbnail.jpg"
    try:
        with Image.open(source) as image:
            square = ImageOps.fit(
                image.convert("RGB"),
                (320, 320),
                method=Image.Resampling.LANCZOS,
            )
            for quality in (88, 80, 72, 64, 56, 48, 40):
                square.save(
                    destination,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                    progressive=True,
                )
                if destination.stat().st_size <= 190_000:
                    return destination
    except (OSError, UnidentifiedImageError) as error:
        logger.info("No se pudo preparar la miniatura (%s)", type(error).__name__)
        destination.unlink(missing_ok=True)
        return None

    destination.unlink(missing_ok=True)
    logger.info("La miniatura superó el tamaño permitido tras comprimirla")
    return None


def _positive_integer(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    duration = int(value)
    return duration if duration > 0 else None


def _check_estimated_size(duration: int | None, quality: str) -> None:
    if duration is None:
        return
    bitrate_kbps = int(quality.removesuffix("K"))
    estimated_bytes = duration * bitrate_kbps * 125
    if estimated_bytes > MAX_UPLOAD_BYTES:
        raise DownloadError(
            "La duración y calidad elegidas probablemente excedan el límite "
            "de envío. Prueba con menor calidad."
        )
