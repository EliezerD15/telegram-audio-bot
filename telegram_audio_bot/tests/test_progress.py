import unittest

from telegram_audio_bot.app import _bold_html, _format_progress
from telegram_audio_bot.downloader import (
    DownloadProgress,
    _parse_progress_line,
)


class ProgressTests(unittest.TestCase):
    def test_parses_progress_and_total_bytes(self) -> None:
        progress = _parse_progress_line(b"TG_PROGRESS|41.5|415|1000|1200\n")
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(progress.percent, 41.5)
        self.assertEqual(progress.downloaded_bytes, 415)
        self.assertEqual(progress.total_bytes, 1000)

    def test_uses_estimated_size_when_exact_size_is_unknown(self) -> None:
        progress = _parse_progress_line(b"TG_PROGRESS|NA|500|NA|1000\n")
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(progress.percent, 50)
        self.assertEqual(progress.total_bytes, 1000)

    def test_renders_percentage_bar(self) -> None:
        text = _format_progress(DownloadProgress(50, 500_000, 1_000_000))
        self.assertIn("50%", text)
        self.assertIn("[██████░░░░░░]", text)

    def test_progress_message_bold_escapes_dynamic_text(self) -> None:
        self.assertEqual(
            _bold_html("<audio> & portada"),
            "<b>&lt;audio&gt; &amp; portada</b>",
        )


if __name__ == "__main__":
    unittest.main()
