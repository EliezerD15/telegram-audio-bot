import json
import math
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from telegram_audio_bot.audio_processing import (
    INVISIBLE_ALBUM,
    embed_cover_art,
    parse_start_time,
    probe_audio,
    set_invisible_album_tag,
    trim_audio,
)
from telegram_audio_bot.downloader import _select_best_thumbnail


class StartTimeTests(unittest.TestCase):
    def test_parses_supported_time_formats(self) -> None:
        self.assertEqual(parse_start_time("0:20"), 20)
        self.assertEqual(parse_start_time("2:40"), 160)
        self.assertEqual(parse_start_time("01:15"), 75)
        self.assertEqual(parse_start_time("1:02:03"), 3723)
        self.assertEqual(parse_start_time("20"), 20)
        self.assertEqual(parse_start_time("0:00"), 0)

    def test_rejects_negative_malformed_and_out_of_range_fields(self) -> None:
        for value in ("-0:20", "0:-1", "0:60", "1:60:00", "1:02:60", "a:20"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_start_time(value)


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg and ffprobe are required for media integration tests",
)
class AudioTrimIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_trim_preserves_cover_tags_and_hides_album_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            work_dir = Path(temp_dir)
            source = work_dir / "source.mp3"
            cover = work_dir / "cover.jpg"
            self._create_fixture(source, cover)

            original_probe = await probe_audio(source)
            self.assertEqual(original_probe.title, "Fixture song")
            self.assertEqual(original_probe.performer, "Fixture artist")
            self.assertTrue(original_probe.cover_streams)

            Image.new("RGB", (128, 128), "green").save(work_dir / "small.jpg")
            Image.new("RGB", (800, 600), "purple").save(work_dir / "largest.png")
            largest = _select_best_thumbnail(work_dir, source)
            self.assertEqual(largest, work_dir / "largest.png")
            await embed_cover_art(source, largest)
            high_quality_probe = await probe_audio(source)
            self.assertEqual(
                (high_quality_probe.cover_streams[0].width, high_quality_probe.cover_streams[0].height),
                (800, 600),
            )

            await set_invisible_album_tag(source)
            result = await trim_audio(
                source_path=source,
                work_dir=work_dir,
                start_seconds=1,
            )

            self.assertEqual(result.filename, "Fixture artist - Fixture song.mp3")
            self.assertTrue(result.audio_path.is_file())
            self.assertTrue(result.thumbnail_path and result.thumbnail_path.is_file())

            trimmed_probe = await probe_audio(result.audio_path)
            self.assertGreater(trimmed_probe.duration_seconds, 1.8)
            self.assertLess(trimmed_probe.duration_seconds, 2.5)
            self.assertTrue(trimmed_probe.cover_streams)
            self.assertEqual(
                (trimmed_probe.cover_streams[0].width, trimmed_probe.cover_streams[0].height),
                (800, 600),
            )

            metadata = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format_tags=album,title,artist",
                        "-of",
                        "json",
                        str(result.audio_path),
                    ],
                    text=True,
                )
            )["format"]["tags"]
            self.assertEqual(metadata["album"], INVISIBLE_ALBUM)
            self.assertEqual(metadata["title"], "Fixture song")
            self.assertEqual(metadata["artist"], "Fixture artist")

            with self.assertRaises(ValueError):
                await trim_audio(
                    source_path=source,
                    work_dir=work_dir,
                    start_seconds=math.ceil(original_probe.duration_seconds),
                )

    @staticmethod
    def _create_fixture(source: Path, cover: Path) -> None:
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=320x320",
                "-frames:v",
                "1",
                str(cover),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=3",
                "-i",
                str(cover),
                "-map",
                "0:a:0",
                "-map",
                "1:v:0",
                "-c:a",
                "libmp3lame",
                "-q:a",
                "4",
                "-c:v",
                "mjpeg",
                "-disposition:v:0",
                "attached_pic",
                "-metadata:s:v:0",
                "title=Album cover",
                "-metadata",
                "title=Fixture song",
                "-metadata",
                "artist=Fixture artist",
                "-metadata",
                "album=Original album",
                "-id3v2_version",
                "3",
                str(source),
            ],
            check=True,
            capture_output=True,
        )


if __name__ == "__main__":
    unittest.main()
