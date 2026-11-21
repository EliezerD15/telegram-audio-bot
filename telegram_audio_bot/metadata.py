from __future__ import annotations

import re
from urllib.parse import urlsplit


_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")


def validate_source_url(url: str) -> str:
    """Accept public YouTube URLs only; reject local and non-HTTP targets."""
    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as error:
        raise ValueError("El enlace no tiene un formato válido.") from error

    is_youtube_host = (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    )
    if (
        parsed.scheme not in {"http", "https"}
        or not is_youtube_host
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and port not in {80, 443})
    ):
        raise ValueError(
            "Por ahora acepto enlaces públicos de YouTube y youtu.be."
        )
    return url.strip()


def resolve_artist_title(info: dict[str, object]) -> tuple[str, str | None]:
    title = _text(info.get("track")) or _text(info.get("title")) or "Audio"
    artist = (
        _text(info.get("artist"))
        or _text(info.get("album_artist"))
        or _text(info.get("creator"))
    )

    if not artist:
        parts = re.split(r"\s[-–—]\s", title, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            artist, title = parts[0].strip(), parts[1].strip()

    if not artist:
        artist = _text(info.get("uploader"))

    return title.strip(), artist


def clean_mp3_filename(title: str, performer: str | None) -> str:
    stem = f"{performer} - {title}" if performer else title
    stem = _INVALID_FILENAME_CHARS.sub(" ", stem)
    stem = _WHITESPACE.sub(" ", stem).strip(" .")
    stem = stem[:170].rstrip(" .") or "audio"
    return f"{stem}.mp3"


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = _WHITESPACE.sub(" ", value).strip()
    return normalized or None
