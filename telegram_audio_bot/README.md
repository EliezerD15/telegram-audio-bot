# Bot de audio para Telegram

Bot asíncrono en Python que convierte un enlace público de YouTube en MP3 y lo
envía con `sendAudio`. El MP3 conserva los metadatos y la portada incrustada;
Telegram también recibe `title`, `performer`, `duration` cuando está disponible
y una miniatura JPEG de hasta 320 × 320 px y menos de 200 KB.
El estado de descarga se actualiza en el chat con una barra de progreso y todos
los mensajes de texto del bot aparecen en negrita.

## Requisitos

- Python 3.11 o posterior
- `ffmpeg` en el `PATH`
- Dependencias de `requirements.txt`
- `TELEGRAM_BOT_TOKEN` creado con BotFather y guardado como secreto

## Ejecutar en Replit

Guarda el token como secreto `TELEGRAM_BOT_TOKEN` y ejecuta desde la raíz del
proyecto:

```sh
python -m telegram_audio_bot.app
```

El flujo de trabajo `Telegram Audio Bot` ejecuta ese mismo comando. El proceso
usa long polling. Si el entorno define `PORT`, también expone `GET /health`
en ese puerto para los health checks de un Web Service; sin `PORT`, no inicia
el servidor HTTP.

## Ejecutar con Docker

Desde la raíz del proyecto:

```sh
docker build -f telegram_audio_bot/Dockerfile -t telegram-audio-bot telegram_audio_bot
docker run --rm -e TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" telegram-audio-bot
```

## Uso

- `/start` o `/ayuda`: instrucciones
- `/calidad 320K`, `/calidad 192K` o `/calidad 128K`: elegir calidad por usuario
- Un mensaje con varios enlaces inicia una lista automáticamente; el bot no los descarga
- `/link`: iniciar una lista para reunir enlaces de uno o varios mensajes
- `/link URL1 URL2 ...`: añadir varios enlaces directamente a la lista
- Responde a un bloque copiado con `/link`; se extraen los enlaces aunque haya fechas y nombres
- `/finlink`: enviar la lista completa, dividida en varios mensajes si supera el límite de Telegram
- Responde a un audio con `r 0:20` o envía `/r 0:20` para quitar lo anterior
- Envía un audio y luego `r 0:20` para recortar el último audio de ese chat
- Envía un enlace individual de YouTube o `youtu.be`

La calidad inicial es `192K`. Se puede cambiar con `DEFAULT_AUDIO_QUALITY`.
Para proteger el proceso, el bot acepta YouTube, limita la concurrencia a dos
descargas y rechaza MP3 finales mayores de 48 MB.

Cada petición usa una carpeta temporal propia. Se elimina después del envío o
ante cualquier error. El bot usa `yt-dlp` sin shell, verifica la ruta final
informada después del postprocesado y conserva la portada embebida aunque
Telegram no acepte la miniatura por alguna anomalía del origen. Descarga las
variantes disponibles de la portada y elige la de mayor resolución para
incrustarla; la miniatura enviada por `sendAudio` se adapta al límite de Telegram.
El recorte admite `MM:SS`, `HH:MM:SS` y segundos enteros; genera MP3, mantiene
las etiquetas y la portada incrustada, y deja el campo de álbum con un carácter
Unicode invisible para evitar que el cliente muestre «Telegram».

## Comprobación local

Desde la raíz:

```sh
python3 -m unittest discover -s telegram_audio_bot/tests
```
