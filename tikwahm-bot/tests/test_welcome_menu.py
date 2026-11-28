import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


class WelcomeMenuTests(unittest.TestCase):
    def setUp(self):
        self.saved_languages = bot._USER_LANGUAGE_OVERRIDES
        bot._USER_LANGUAGE_OVERRIDES = {}

    def tearDown(self):
        bot._USER_LANGUAGE_OVERRIDES = self.saved_languages

    @staticmethod
    def arun(awaitable):
        return asyncio.run(awaitable)

    @staticmethod
    def button_rows(message):
        return [
            block["buttons"]
            for block in message["blocks"]
            if block.get("type") == "buttons"
        ]

    def test_arabic_home_matches_reference_and_keeps_first_name(self):
        user = SimpleNamespace(
            id=101, first_name="وهم", language_code="ar"
        )
        message = bot._welcome_rich_message(user, "ar")
        paragraphs = [
            block["text"] for block in message["blocks"]
            if block.get("type") == "paragraph"
        ]

        self.assertEqual(
            paragraphs[0], "• مرحباً وهم 👋 في بوت معلومات تيك توك"
        )
        self.assertIn("مجموعة قوية من أدوات TikTok", paragraphs[1])
        self.assertEqual(paragraphs[2], "أرسل يوزر أو رابط مقطع.")
        rows = self.button_rows(message)
        self.assertEqual(
            [[button["text"] for button in row] for row in rows],
            [["القسم الخاص"], ["قسم التحميل", "قسم البحث"], ["تغيير اللغة"]],
        )
        self.assertEqual(
            [[button["text"] for button in reversed(row)] for row in rows],
            [["القسم الخاص"], ["قسم البحث", "قسم التحميل"], ["تغيير اللغة"]],
        )
        self.assertEqual(
            [[button["callback_data"] for button in row] for row in rows],
            [["menu:private"], ["menu:download", "menu:search"], ["lang:choose"]],
        )
        self.assertTrue(
            all("style" not in button for row in rows for button in row)
        )
        self.assertNotIn(
            "download:video",
            [button["callback_data"] for row in rows for button in row],
        )

    def test_language_picker_offers_arabic_and_english_separately(self):
        message = bot._language_rich_message("ar")
        rows = self.button_rows(message)
        self.assertEqual(
            [[button["text"] for button in row] for row in rows],
            [["العربية", "English"], ["رجوع"]],
        )
        self.assertEqual(
            [[button["callback_data"] for button in row] for row in rows],
            [["lang:ar", "lang:en"], ["menu:home"]],
        )
        self.assertEqual(
            [[button["style"] for button in row] for row in rows],
            [["primary", "primary"], ["primary"]],
        )

    def test_language_choose_callback_opens_picker_without_changing_language(self):
        call = SimpleNamespace(
            id="callback-1",
            data="lang:choose",
            from_user=SimpleNamespace(id=101, first_name="وهم", language_code="ar"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=202), message_id=303
            ),
        )
        with patch.object(
            bot.bot, "answer_callback_query", new_callable=AsyncMock
        ) as answer, patch.object(
            bot, "_send_rich_menu", new_callable=AsyncMock
        ) as send_menu:
            self.arun(bot.language_callback(call))

        answer.assert_awaited_once_with("callback-1")
        send_menu.assert_awaited_once()
        self.assertEqual(send_menu.await_args.args[0], 202)
        self.assertEqual(send_menu.await_args.args[1], bot._language_rich_message("ar"))
        self.assertEqual(send_menu.await_args.kwargs["reply_to_message_id"], 303)
        self.assertNotIn(101, bot._USER_LANGUAGE_OVERRIDES)

    def test_video_download_button_is_only_in_download_section(self):
        home = bot._welcome_rich_message(
            SimpleNamespace(first_name="وهم", language_code="ar"), "ar"
        )
        download = bot._download_rich_message("ar")
        home_callbacks = [
            button["callback_data"]
            for row in self.button_rows(home)
            for button in row
        ]
        download_callbacks = [
            button["callback_data"]
            for row in self.button_rows(download)
            for button in row
        ]
        self.assertNotIn("download:video", home_callbacks)
        self.assertIn("download:video", download_callbacks)


if __name__ == "__main__":
    unittest.main()
