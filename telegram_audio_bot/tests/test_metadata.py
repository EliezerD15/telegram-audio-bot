import unittest

from telegram_audio_bot.metadata import (
    clean_mp3_filename,
    resolve_artist_title,
    validate_source_url,
)


class MetadataTests(unittest.TestCase):
    def test_uses_embedded_artist_and_track(self) -> None:
        title, performer = resolve_artist_title(
            {"artist": "Björk", "track": "Jóga", "title": "Album"}
        )
        self.assertEqual(title, "Jóga")
        self.assertEqual(performer, "Björk")

    def test_splits_artist_from_title_only_when_unset(self) -> None:
        title, performer = resolve_artist_title(
            {"title": "Artista - Canción"}
        )
        self.assertEqual(title, "Canción")
        self.assertEqual(performer, "Artista")

    def test_falls_back_without_inventing_artist(self) -> None:
        title, performer = resolve_artist_title({"title": "Tema instrumental"})
        self.assertEqual(title, "Tema instrumental")
        self.assertIsNone(performer)

    def test_filename_is_readable_and_safe(self) -> None:
        self.assertEqual(
            clean_mp3_filename("Tema: final/versión", "Artista"),
            "Artista - Tema final versión.mp3",
        )

    def test_accepts_youtube_and_rejects_untrusted_hosts(self) -> None:
        self.assertEqual(
            validate_source_url("https://youtu.be/abc123"),
            "https://youtu.be/abc123",
        )
        with self.assertRaises(ValueError):
            validate_source_url("http://127.0.0.1/private")
        with self.assertRaises(ValueError):
            validate_source_url("https://youtube.com.example.org/watch?v=abc")


if __name__ == "__main__":
    unittest.main()
