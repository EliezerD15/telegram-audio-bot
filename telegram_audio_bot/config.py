from __future__ import annotations

import os


ALLOWED_QUALITIES = ("320K", "192K", "128K")
DEFAULT_QUALITY = os.getenv("DEFAULT_AUDIO_QUALITY", "192K").upper()
MAX_UPLOAD_BYTES = 48_000_000
DOWNLOAD_TIMEOUT_SECONDS = 20 * 60
MAX_CONCURRENT_DOWNLOADS = 2


def validate_configuration() -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Falta la variable de entorno TELEGRAM_BOT_TOKEN.")
    if DEFAULT_QUALITY not in ALLOWED_QUALITIES:
        raise RuntimeError(
            "DEFAULT_AUDIO_QUALITY debe ser 320K, 192K o 128K."
        )
    return token
