from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from telegram_audio_bot.config import MAX_UPLOAD_BYTES
from telegram_audio_bot.metadata import clean_mp3_filename, resolve_artist_title


logger = logging.getLogger(__name__)

INVISIBLE_ALBUM = "\u200b"
PROCESS_TIMEOUT_SECONDS = 10 * 60
PROBE_TIMEOUT_SECONDS = 30


class AudioProcessingError(RuntimeError):
    """An audio probe, trim, or metadata-preservation failure."""


@dataclass(frozen=True)
class CoverStream:
    index: int
    codec: str
    width: int | None
    height: int | None


@dataclass(frozen=True)
class AudioProbe:
    duration_seconds: float
    title: str | None
    performer: str | None
    audio_stream_index: int
    cover_streams: tuple[CoverStream, ...]


@dataclass(frozen=True)
class TrimmedAudio:
    audio_path: Path
    thumbnail_path: Path | None
    filename: str
    title: str
    performer: str | None
    duration: int | None


def parse_start_time(value: str) -> int:
    """Parse seconds, M:SS, or H:MM:SS into a non-negative second offset."""
    parts = value.strip().split(":")
    if len(parts) not in {1, 2, 3} or any(
        not part.isdigit() for part in parts
    ):
        raise ValueError("Usa un tiempo como 0:20, 2:40 o 01:15.")

    numbers = [int(part) for part in parts]
    if len(numbers) == 1:
        return numbers[0]
    if len(numbers) == 2:
        minutes, seconds = numbers
        if seconds >= 60:
            raise ValueError("Los segundos deben estar entre 00 y 59.")
        return minutes * 60 + seconds

    hours, minutes, seconds = numbers
    if minutes >= 60 or seconds >= 60:
        raise ValueError("En el formato HH:MM:SS, minutos y segundos van de 00 a 59.")
    return hours * 3600 + minutes * 60 + seconds


async def probe_audio(audio_path: Path) -> AudioProbe:
    if not audio_path.is_file():
        raise AudioProcessingError("No se encontró el archivo de audio.")

    output = await _run_tool(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(audio_path),
        ],
        timeout=PROBE_TIMEOUT_SECONDS,
        error_message="No pude leer la duración o los metadatos del audio.",
    )
    try:
        result = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise AudioProcessingError("No pude leer los metadatos del audio.") from error

    streams = result.get("streams", [])
    if not isinstance(streams, list):
        streams = []
    audio_stream = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ),
        None,
    )
    if audio_stream is None:
        raise AudioProcessingError("El archivo no contiene una pista de audio.")

    format_info = result.get("format", {})
    if not isinstance(format_info, dict):
        format_info = {}
    duration = _float_or_none(format_info.get("duration"))
    if duration is None:
        duration = _float_or_none(audio_stream.get("duration"))
    if duration is None or duration <= 0:
        raise AudioProcessingError("No pude determinar la duración del audio.")

    tags = _combined_tags(format_info.get("tags"), audio_stream.get("tags"))
    title = _tag(tags, "title")
    performer = (
        _tag(tags, "artist")
        or _tag(tags, "performer")
        or _tag(tags, "album_artist")
    )
    covers = tuple(
        CoverStream(
            index=int(stream["index"]),
            codec=str(stream.get("codec_name") or ""),
            width=_int_or_none(stream.get("width")),
            height=_int_or_none(stream.get("height")),
        )
        for stream in streams
        if isinstance(stream, dict)
        and stream.get("codec_type") == "video"
        and isinstance(stream.get("disposition"), dict)
        and stream["disposition"].get("attached_pic") == 1
        and isinstance(stream.get("index"), int)
    )
    return AudioProbe(
        duration_seconds=duration,
        title=title,
        performer=performer,
        audio_stream_index=int(audio_stream["index"]),
        cover_streams=covers,
    )


async def trim_audio(
    source_path: Path,
    work_dir: Path,
    start_seconds: int,
    preferred_title: str | None = None,
    preferred_performer: str | None = None,
) -> TrimmedAudio:
    probe = await probe_audio(source_path)
    if start_seconds < 0:
        raise ValueError("El tiempo de inicio no puede ser negativo.")
    if start_seconds >= probe.duration_seconds:
        raise ValueError("El tiempo de inicio debe ser menor que la duración del audio.")
    if probe.duration_seconds - start_seconds < 0.1:
        raise ValueError("El fragmento restante es demasiado corto para generar un MP3.")

    raw_title = preferred_title or probe.title or "Audio"
    raw_performer = preferred_performer or probe.performer
    title, performer = resolve_artist_title(
        {"title": raw_title, "artist": raw_performer}
    )

    temporary_path = work_dir / "trimmed-output.mp3"
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(source_path),
        "-map",
        f"0:{probe.audio_stream_index}",
    ]
    for cover in probe.cover_streams:
        command.extend(["-map", f"0:{cover.index}"])
    command.extend(
        [
            "-map_metadata",
            "0",
            "-filter:a:0",
            f"atrim=start={start_seconds},asetpts=PTS-STARTPTS",
            "-c:a",
            "libmp3lame",
            "-q:a",
            "2",
            "-id3v2_version",
            "3",
        ]
    )
    if probe.cover_streams:
        if all(cover.codec == "mjpeg" for cover in probe.cover_streams):
            command.extend(["-c:v", "copy"])
        else:
            command.extend(["-c:v", "mjpeg", "-q:v", "2"])
        for index in range(len(probe.cover_streams)):
            command.extend(
                [
                    f"-disposition:v:{index}",
                    "attached_pic",
                    f"-metadata:s:v:{index}",
                    "title=Album cover",
                ]
            )
    command.extend(
        [
            "-metadata",
            f"title={title}",
            "-metadata",
            f"album={INVISIBLE_ALBUM}",
        ]
    )
    if performer:
        command.extend(["-metadata", f"artist={performer}"])
    command.append(str(temporary_path))

    await _run_tool(
        command,
        timeout=PROCESS_TIMEOUT_SECONDS,
        error_message="ffmpeg no pudo recortar el archivo de audio.",
    )
    if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
        raise AudioProcessingError("ffmpeg no generó el audio recortado.")
    if temporary_path.stat().st_size > MAX_UPLOAD_BYTES:
        raise AudioProcessingError(
            "El audio recortado supera el límite de envío de Telegram (48 MB)."
        )

    output_probe = await probe_audio(temporary_path)
    filename = clean_mp3_filename(title, performer)
    final_path = work_dir / filename
    temporary_path.replace(final_path)
    thumbnail_path = await _make_cover_thumbnail(
        final_path,
        output_probe.cover_streams,
        work_dir,
    )
    remaining = max(0, int(round(output_probe.duration_seconds)))
    return TrimmedAudio(
        audio_path=final_path,
        thumbnail_path=thumbnail_path,
        filename=filename,
        title=title,
        performer=performer,
        duration=remaining or None,
    )


async def set_invisible_album_tag(audio_path: Path) -> None:
    """Remux an MP3 without re-encoding and replace its album tag invisibly."""
    probe = await probe_audio(audio_path)
    temporary_path = audio_path.with_name(f".{audio_path.stem}-album.mp3")
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(audio_path),
        "-map",
        f"0:{probe.audio_stream_index}",
    ]
    for cover in probe.cover_streams:
        command.extend(["-map", f"0:{cover.index}"])
    command.extend(
        [
            "-map_metadata",
            "0",
            "-c",
            "copy",
            "-id3v2_version",
            "3",
            "-metadata",
            f"album={INVISIBLE_ALBUM}",
        ]
    )
    for index in range(len(probe.cover_streams)):
        command.extend([f"-disposition:v:{index}", "attached_pic"])
    command.append(str(temporary_path))

    try:
        await _run_tool(
            command,
            timeout=PROCESS_TIMEOUT_SECONDS,
            error_message="No pude guardar los metadatos del MP3.",
        )
        if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
            raise AudioProcessingError("No pude guardar los metadatos del MP3.")
        temporary_path.replace(audio_path)
    finally:
        temporary_path.unlink(missing_ok=True)


async def embed_cover_art(audio_path: Path, cover_path: Path) -> None:
    """Replace embedded art with the selected highest-resolution thumbnail."""
    if not cover_path.is_file():
        raise AudioProcessingError("No se encontró la portada de mayor resolución.")
    probe = await probe_audio(audio_path)
    temporary_path = audio_path.with_name(f".{audio_path.stem}-cover.mp3")
    embed_path = cover_path
    converted_path: Path | None = None
    if cover_path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        converted_path = audio_path.with_name(f".{audio_path.stem}-cover.png")
        try:
            with Image.open(cover_path) as image:
                image.seek(0)
                mode = "RGBA" if "A" in image.getbands() else "RGB"
                image.convert(mode).save(converted_path, format="PNG", optimize=True)
        except (OSError, UnidentifiedImageError) as error:
            raise AudioProcessingError(
                "No pude leer la portada de mayor resolución."
            ) from error
        embed_path = converted_path

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(audio_path),
        "-i",
        str(embed_path),
        "-map",
        f"0:{probe.audio_stream_index}",
        "-map",
        "1:v:0",
        "-map_metadata",
        "0",
        "-c:a",
        "copy",
        "-c:v",
        "copy",
        "-id3v2_version",
        "3",
        "-disposition:v:0",
        "attached_pic",
        "-metadata:s:v:0",
        "title=Album cover",
        "-metadata:s:v:0",
        "comment=Cover (front)",
        str(temporary_path),
    ]

    try:
        await _run_tool(
            command,
            timeout=PROCESS_TIMEOUT_SECONDS,
            error_message="No pude incrustar la portada de mayor resolución.",
        )
        if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
            raise AudioProcessingError(
                "ffmpeg no generó el MP3 con la portada de mayor resolución."
            )
        temporary_path.replace(audio_path)
    finally:
        temporary_path.unlink(missing_ok=True)
        if converted_path is not None:
            converted_path.unlink(missing_ok=True)


async def _make_cover_thumbnail(
    audio_path: Path,
    covers: tuple[CoverStream, ...],
    work_dir: Path,
) -> Path | None:
    if not covers:
        return None
    extracted = work_dir / "extracted-cover.png"
    destination = work_dir / "telegram-thumbnail.jpg"
    await _run_tool(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            str(extracted),
        ],
        timeout=PROBE_TIMEOUT_SECONDS,
        error_message="No pude preparar la miniatura de la portada.",
    )
    try:
        with Image.open(extracted) as image:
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
    finally:
        extracted.unlink(missing_ok=True)

    destination.unlink(missing_ok=True)
    return None


async def _run_tool(
    command: list[str],
    timeout: int,
    error_message: str,
) -> str:
    executable = command[0]
    if shutil.which(executable) is None:
        raise AudioProcessingError(f"No se encontró {executable} en el sistema.")

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as error:
        raise AudioProcessingError(f"No se pudo iniciar {executable}.") from error

    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )
    except asyncio.TimeoutError as error:
        await _terminate_process(process)
        raise AudioProcessingError(
            "El procesamiento de audio tardó demasiado."
        ) from error
    except asyncio.CancelledError:
        await _terminate_process(process)
        raise

    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        logger.info(
            "%s terminó con código %s%s",
            executable,
            process.returncode,
            f": {detail[-500:]}" if detail else "",
        )
        raise AudioProcessingError(error_message)
    return stdout.decode("utf-8", errors="replace")


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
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


def _combined_tags(*tag_groups: object) -> dict[str, object]:
    combined: dict[str, object] = {}
    for group in tag_groups:
        if isinstance(group, dict):
            combined.update({str(key).lower(): value for key, value in group.items()})
    return combined


def _tag(tags: dict[str, object], name: str) -> str | None:
    value = tags.get(name.lower())
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _float_or_none(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
