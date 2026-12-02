import os
import socket
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import AsyncMock, patch

from telegram_audio_bot.app import (
    _append_link_collection,
    _bold_html,
    _extract_youtube_links,
    _format_progress,
    _get_link_collection,
    _group_link_messages,
    handle_text,
    link_finish_command,
    start_health_server,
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


class LinkCollectionHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_multiple_messages_collect_without_downloading(self) -> None:
        context = SimpleNamespace(user_data={})
        user = SimpleNamespace(id=77)
        first_links = (
            "https://youtube.com/watch?v=first "
            "https://youtube.com/watch?v=second"
        )
        first_message = SimpleNamespace(
            text=first_links,
            chat_id=123,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=first_message,
            effective_user=user,
        )

        with patch("telegram_audio_bot.app.download_audio", new_callable=AsyncMock) as download:
            await handle_text(update, context)
            self.assertEqual(
                _get_link_collection(context.user_data, 123),
                [
                    "https://youtube.com/watch?v=first",
                    "https://youtube.com/watch?v=second",
                ],
            )

            second_message = SimpleNamespace(
                text="https://youtu.be/third",
                chat_id=123,
                reply_text=AsyncMock(),
            )
            update.effective_message = second_message
            await handle_text(update, context)
            download.assert_not_awaited()

        finish_message = SimpleNamespace(
            chat_id=123,
            reply_text=AsyncMock(),
        )
        update.effective_message = finish_message
        await link_finish_command(update, context)

        sent_text = finish_message.reply_text.await_args.args[0]
        self.assertIn("https://youtube.com/watch?v=first", sent_text)
        self.assertIn("https://youtube.com/watch?v=second", sent_text)
        self.assertIn("https://youtu.be/third", sent_text)
        self.assertLess(
            sent_text.index("v=first"),
            sent_text.index("v=second"),
        )
        self.assertLess(
            sent_text.index("v=second"),
            sent_text.index("youtu.be/third"),
        )
        self.assertIsNone(_get_link_collection(context.user_data, 123))

    async def test_finish_sends_long_list_as_multiple_messages(self) -> None:
        context = SimpleNamespace(user_data={})
        links = [
            "https://youtube.com/watch?v=" + "a" * 2050,
            "https://youtube.com/watch?v=" + "b" * 2050,
        ]
        _append_link_collection(context.user_data, 555, links)
        message = SimpleNamespace(
            chat_id=555,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(effective_message=message)

        await link_finish_command(update, context)

        self.assertEqual(message.reply_text.await_count, 2)
        self.assertIn("v=" + "a" * 20, message.reply_text.await_args_list[0].args[0])
        self.assertIn("v=" + "b" * 20, message.reply_text.await_args_list[1].args[0])


class HealthServerTests(unittest.TestCase):
    def test_health_endpoint_returns_ok(self) -> None:
        with socket.socket() as socket_probe:
            socket_probe.bind(("127.0.0.1", 0))
            port = socket_probe.getsockname()[1]

        with patch.dict(os.environ, {"PORT": str(port)}):
            server = start_health_server()
        assert server is not None

        try:
            with urlopen(
                f"http://127.0.0.1:{server.server_port}/health",
                timeout=2,
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"ok\n")

            with self.assertRaises(HTTPError) as error:
                urlopen(
                    f"http://127.0.0.1:{server.server_port}/",
                    timeout=2,
                )
            self.assertEqual(error.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_health_server_is_skipped_without_port(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(start_health_server())


if __name__ == "__main__":
    unittest.main()
