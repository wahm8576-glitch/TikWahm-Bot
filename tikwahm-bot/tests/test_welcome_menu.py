import asyncio
import json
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
            paragraphs[0], "• مرحباً ~ وهم 👋 في بوت معلومات تيك توك"
        )
        self.assertIn("❝ بوت متقدم يوفر مجموعة قوية من أدوات TikTok", paragraphs[1])
        self.assertEqual(paragraphs[2], "أرسل يوزر أو رابط مقطع.")
        self.assertEqual(paragraphs[3], "❝ يمكنك استخدام الأقسام من الأزرار بالأسفل. ❞")
        self.assertEqual(self.button_rows(message), [])
        keyboard = bot._welcome_reply_keyboard("ar")
        keyboard_payload = json.loads(keyboard.to_json())
        rows = keyboard_payload["keyboard"]
        self.assertEqual(
            [[button["text"] for button in row] for row in rows],
            [["القسم الخاص 🔐"], ["قسم البحث 🪐", "قسم التحميل ⬇️"], ["تغيير اللغة 🌐"]],
        )
        self.assertTrue(keyboard_payload["resize_keyboard"])
        self.assertNotIn("one_time_keyboard", keyboard_payload)
        self.assertEqual(bot._welcome_button_action("قسم البحث 🪐", "ar"), "search")
        self.assertEqual(bot._welcome_button_action("قسم التحميل ⬇️", "ar"), "download")
        self.assertEqual(bot._welcome_button_action("تغيير اللغة 🌐", "ar"), "change_language")
        self.assertEqual(bot._welcome_button_action("قسم البحث", "ar"), "search")
        self.assertIsNone(bot._welcome_button_action("تحميل الفيديو", "ar"))

    def test_english_reply_keyboard_preserves_layout_and_button_actions(self):
        keyboard = bot._welcome_reply_keyboard("en")
        self.assertEqual(
            [[button["text"] for button in row] for row in json.loads(keyboard.to_json())["keyboard"]],
            [["Private Section 🔐"], ["Search Section 🪐", "Download Section ⬇️"], ["Change language 🌐"]],
        )
        self.assertEqual(
            bot._welcome_button_action("Change language 🌐", "en"), "change_language"
        )

    def test_legacy_menu_text_routes_to_matching_menu_section(self):
        user = SimpleNamespace(id=404, first_name="وهم", language_code="ar")
        message = SimpleNamespace(
            text="قسم البحث 🪐",
            from_user=user,
            chat=SimpleNamespace(id=202, type="private"),
            message_id=303,
        )
        with patch.object(bot, "ADMIN_PANEL_COMMAND", ""), patch.object(
            bot, "_SUPPORT_PENDING_USER_IDS", set()
        ), patch.object(bot, "_ADMIN_PENDING_PRICE_USER_ID", None), patch.object(
            bot, "_pending_tiktok_download_key", return_value=None
        ), patch.object(
            bot, "_extract_tiktok_video_url", return_value=None
        ), patch.object(
            bot, "_send_menu_section", new_callable=AsyncMock
        ) as send_section:
            self.arun(bot.handle_username_message(message))

        send_section.assert_awaited_once_with(
            202, user, "search", reply_to_message_id=303
        )

    def test_welcome_sender_attaches_reply_keyboard_below_message(self):
        user = SimpleNamespace(id=101, first_name="وهم", language_code="ar")
        with patch.object(bot, "_send_rich_menu", new_callable=AsyncMock) as send_menu:
            self.arun(bot._send_welcome_menu(202, user, reply_to_message_id=303))

        send_menu.assert_awaited_once()
        self.assertEqual(send_menu.await_args.args[0], 202)
        self.assertEqual(send_menu.await_args.kwargs["reply_to_message_id"], 303)
        keyboard = send_menu.await_args.kwargs["reply_markup"]
        self.assertIsInstance(keyboard, bot.types.ReplyKeyboardMarkup)
        self.assertEqual(
            [[button["text"] for button in row] for row in json.loads(keyboard.to_json())["keyboard"]],
            [["القسم الخاص 🔐"], ["قسم البحث 🪐", "قسم التحميل ⬇️"], ["تغيير اللغة 🌐"]],
        )

    def test_rich_sender_serializes_reply_keyboard_separately(self):
        keyboard = bot._welcome_reply_keyboard("ar")
        with patch.object(bot.apihelper, "_make_request") as make_request:
            self.arun(
                bot._send_rich_menu(
                    202,
                    {"blocks": [{"type": "paragraph", "text": "welcome"}]},
                    reply_markup=keyboard,
                )
            )

        params = make_request.call_args.kwargs["params"]
        self.assertEqual(
            json.loads(params["reply_markup"]),
            json.loads(keyboard.to_json()),
        )
        self.assertIn("keyboard", json.loads(params["reply_markup"]))
        self.assertNotIn("inline_keyboard", json.loads(params["reply_markup"]))
        self.assertNotIn("buttons", json.loads(params["rich_message"])["blocks"][0])

    def test_start_sends_reply_keyboard_without_clearing_it(self):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=101, first_name="وهم", language_code="ar"),
            chat=SimpleNamespace(id=202),
            message_id=303,
        )
        with patch.object(
            bot, "_send_rich_menu", new_callable=AsyncMock
        ) as send_menu:
            self.arun(bot.send_welcome(message))

        keyboard = send_menu.await_args.kwargs["reply_markup"]
        self.assertIsInstance(keyboard, bot.types.ReplyKeyboardMarkup)
        self.assertIn("keyboard", json.loads(keyboard.to_json()))

    def test_legacy_keyboard_cleanup_deletes_its_invisible_message(self):
        cleanup_message = SimpleNamespace(message_id=404)
        with patch.object(
            bot.bot, "send_message", new_callable=AsyncMock, return_value=cleanup_message
        ) as send_message, patch.object(
            bot.bot, "delete_message", new_callable=AsyncMock
        ) as delete_message:
            self.arun(bot._remove_legacy_reply_keyboard(202))

        send_message.assert_awaited_once()
        self.assertIsInstance(send_message.await_args.kwargs["reply_markup"], bot.types.ReplyKeyboardRemove)
        delete_message.assert_awaited_once_with(202, 404)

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
