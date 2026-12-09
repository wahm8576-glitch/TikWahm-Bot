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
        blocks = message["blocks"]

        self.assertEqual(
            [block["type"] for block in blocks],
            ["paragraph", "blockquote", "paragraph", "blockquote"],
        )
        self.assertEqual(blocks[0]["text"], "• مرحباً ~ وهم 👋 في بوت معلومات تيك توك")
        self.assertEqual(
            blocks[1]["blocks"][0]["text"],
            "بوت متقدم يوفر مجموعة قوية من أدوات TikTok، ويتيح لك استخراج المعلومات العامة "
            "والمتقدمة للحسابات، وتحميل الفيديوهات والصور والستوري والموسيقى، واستخدام أدوات "
            "إدارة الحساب، إضافة إلى خدمات التفاعل مثل زيادة المشاهدات والمتابعين والإعجابات، "
            "مع نظام بحث متكامل عبر اليوزر أو الرقم أو البريد أو الـ ID.",
        )
        self.assertEqual(blocks[2]["text"], "أرسل يوزر أو رابط مقطع.")
        self.assertEqual(
            blocks[3]["blocks"][0]["text"],
            "يمكنك استخدام الأقسام من الأزرار بالأسفل.",
        )
        self.assertEqual(self.button_rows(message), [])
        keyboard = bot._welcome_inline_keyboard("ar")
        rows = keyboard.to_dict()["inline_keyboard"]
        self.assertEqual(
            [[button["text"] for button in row] for row in rows],
            [["القسم الخاص 🔐"], ["قسم البحث 🪐", "قسم التحميل ⬇️"], ["تغيير اللغة 🌐"]],
        )
        self.assertEqual(
            [[button["callback_data"] for button in row] for row in rows],
            [["menu:private"], ["menu:search", "menu:download"], ["lang:choose"]],
        )
        self.assertEqual(bot._welcome_button_action("قسم البحث 🪐", "ar"), "search")
        self.assertEqual(bot._welcome_button_action("قسم التحميل ⬇️", "ar"), "download")
        self.assertEqual(bot._welcome_button_action("تغيير اللغة 🌐", "ar"), "change_language")
        self.assertEqual(bot._welcome_button_action("قسم البحث", "ar"), "search")
        self.assertIsNone(bot._welcome_button_action("تحميل الفيديو", "ar"))

    def test_english_welcome_uses_matching_quote_blocks(self):
        message = bot._welcome_rich_message(
            SimpleNamespace(first_name="Taylor", language_code="en"), "en"
        )
        self.assertEqual(
            [block["type"] for block in message["blocks"]],
            ["paragraph", "blockquote", "paragraph", "blockquote"],
        )
        self.assertEqual(
            message["blocks"][1]["blocks"][0]["text"],
            bot._WELCOME_COPY["en"]["description"],
        )
        self.assertEqual(
            message["blocks"][3]["blocks"][0]["text"],
            bot._WELCOME_COPY["en"]["sections"],
        )

    def test_new_users_default_to_arabic_but_can_choose_english(self):
        user = SimpleNamespace(id=505, language_code="en")
        self.assertEqual(bot._user_language(user), "ar")
        bot._USER_LANGUAGE_OVERRIDES[505] = "en"
        self.assertEqual(bot._user_language(user), "en")

    def test_home_menu_shows_vip_hub_and_free_trial_when_configured(self):
        with patch.object(
            bot.ADMIN_PANEL, "private_section_is_vip", return_value=True
        ), patch.object(
            bot.ADMIN_PANEL, "vip_trial_available", return_value=True
        ):
            keyboard = bot._welcome_inline_keyboard("ar", user_id=606)

        rows = keyboard.to_dict()["inline_keyboard"]
        self.assertEqual(
            [[button["text"] for button in row] for row in rows],
            [
                ["ميزات VIP 👑"],
                ["قسم البحث 🪐", "قسم التحميل ⬇️"],
                ["ابدأ تجربة VIP المجانية 🎁"],
                ["تغيير اللغة 🌐"],
            ],
        )
        self.assertEqual(rows[0][0]["callback_data"], "menu:vip")
        self.assertEqual(rows[2][0]["callback_data"], "vip:trial")

    def test_private_section_is_gated_by_vip_only_when_merged(self):
        user = SimpleNamespace(id=707, first_name="User", language_code="en")
        bot._USER_LANGUAGE_OVERRIDES[707] = "en"
        with patch.object(
            bot.ADMIN_PANEL, "private_section_is_vip", return_value=True
        ), patch.object(
            bot.ADMIN_PANEL, "is_vip", return_value=False
        ), patch.object(
            bot.ADMIN_PANEL, "vip_trial_available", return_value=True
        ), patch.object(
            bot, "_send_rich_menu", new_callable=AsyncMock
        ) as send_menu, patch.object(
            bot.PRIVATE_SECTION, "send_menu", new_callable=AsyncMock
        ) as private_menu:
            self.arun(bot._send_menu_section(101, user, "private"))

        private_menu.assert_not_awaited()
        send_menu.assert_awaited_once()
        self.assertIn("part of VIP", send_menu.await_args.args[1]["blocks"][0]["text"])
        callbacks = [
            button["callback_data"]
            for row in send_menu.await_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
            for button in row
        ]
        self.assertIn("vip:trial", callbacks)

    def test_english_inline_keyboard_preserves_layout_and_button_actions(self):
        keyboard = bot._welcome_inline_keyboard("en")
        self.assertEqual(
            [[button["text"] for button in row] for row in keyboard.to_dict()["inline_keyboard"]],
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

    def test_welcome_sender_attaches_inline_keyboard_below_message(self):
        user = SimpleNamespace(id=101, first_name="وهم", language_code="ar")
        with patch.object(bot, "_send_rich_menu", new_callable=AsyncMock) as send_menu:
            self.arun(bot._send_welcome_menu(202, user, reply_to_message_id=303))

        send_menu.assert_awaited_once()
        self.assertEqual(send_menu.await_args.args[0], 202)
        self.assertEqual(send_menu.await_args.kwargs["reply_to_message_id"], 303)
        keyboard = send_menu.await_args.kwargs["reply_markup"]
        self.assertIsInstance(keyboard, bot.types.InlineKeyboardMarkup)
        self.assertEqual(
            [[button["text"] for button in row] for row in keyboard.to_dict()["inline_keyboard"]],
            [["القسم الخاص 🔐"], ["قسم البحث 🪐", "قسم التحميل ⬇️"], ["تغيير اللغة 🌐"]],
        )

    def test_rich_sender_serializes_inline_keyboard_separately(self):
        keyboard = bot._welcome_inline_keyboard("ar")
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
        self.assertIn("inline_keyboard", json.loads(params["reply_markup"]))
        self.assertNotIn("keyboard", json.loads(params["reply_markup"]))
        self.assertNotIn("buttons", json.loads(params["rich_message"])["blocks"][0])

    def test_start_removes_legacy_reply_keyboard_before_welcome(self):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=101, first_name="وهم", language_code="ar"),
            chat=SimpleNamespace(id=202),
            message_id=303,
        )
        with patch.object(
            bot, "_remove_legacy_reply_keyboard", new_callable=AsyncMock
        ) as remove_keyboard, patch.object(
            bot, "_send_rich_menu", new_callable=AsyncMock
        ) as send_menu:
            self.arun(bot.send_welcome(message))

        remove_keyboard.assert_awaited_once_with(202)
        self.assertIn("inline_keyboard", send_menu.await_args.kwargs["reply_markup"].to_dict())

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
            for row in bot._download_inline_keyboard("ar").to_dict()["inline_keyboard"]
            for button in row
        ]
        self.assertNotIn("download:video", home_callbacks)
        self.assertIn("download:video", download_callbacks)
        self.assertEqual(self.button_rows(download), [])


if __name__ == "__main__":
    unittest.main()
