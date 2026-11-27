import unittest

from telegram_audio_bot.app import (
    _bold_html,
    _extract_youtube_links,
    _format_progress,
    _group_link_messages,
)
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


class LinkCommandTests(unittest.TestCase):
    def test_extracts_and_preserves_youtube_link_order(self) -> None:
        links = _extract_youtube_links(
            "/link https://youtube.com/watch?v=first, "
            "https://youtu.be/second."
        )
        self.assertEqual(
            links,
            [
                "https://youtube.com/watch?v=first",
                "https://youtu.be/second",
            ],
        )

    def test_extracts_only_links_from_timestamped_chat_export(self) -> None:
        exported_messages = (
            "[27/11/2026 7:59 a.\u00a0m.] Eliezer David: "
            "https://www.youtube.com/watch?v=zmQBDH5JhXo\n"
            "[27/11/2026 7:59 a.\u00a0m.] Eliezer David: "
            "https://www.youtube.com/watch?v=BM4IufnKQ14\n"
            "[27/11/2026 8:00 a.\u00a0m.] Eliezer David: "
            "https://www.youtube.com/watch?v=ghnzrArNmz0"
        )
        self.assertEqual(
            _extract_youtube_links(exported_messages),
            [
                "https://www.youtube.com/watch?v=zmQBDH5JhXo",
                "https://www.youtube.com/watch?v=BM4IufnKQ14",
                "https://www.youtube.com/watch?v=ghnzrArNmz0",
            ],
        )

    def test_rejects_unsupported_hosts(self) -> None:
        with self.assertRaisesRegex(ValueError, "YouTube"):
            _extract_youtube_links("https://example.com/audio")

    def test_groups_long_lists_without_losing_links(self) -> None:
        links = [
            "https://youtube.com/watch?v=first",
            "https://youtube.com/watch?v=second",
            "https://youtube.com/watch?v=third",
        ]
        chunks = _group_link_messages(links, limit=55)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(
            [link for chunk in chunks for link in chunk.split(", ")],
            links,
        )

    def test_rejects_link_longer_than_message_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "demasiado largo"):
            _group_link_messages(["https://youtube.com/" + "x" * 20], limit=10)


if __name__ == "__main__":
    unittest.main()
