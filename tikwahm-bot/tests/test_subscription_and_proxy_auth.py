import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot
from admin_panel import ADMIN_USER_ID
from proxy_admin import PAGE, _verify_password, build_password_hash


class SubscriptionAndProxyAuthTests(unittest.TestCase):
    def test_subscription_terms_contain_no_management_commands(self):
        text = bot._country_terms_text(75)
        self.assertIn("اشتراك واحد يفتح دولة الحساب الأصلية", text)
        self.assertIn("السعر: 75 ⭐ كل 30 يومًا.", text)
        self.assertNotIn("/subscription", text)
        self.assertNotIn("/cancel_subscription", text)
        self.assertNotIn("/support", text)
        self.assertNotIn("أوافق على الشروط وأتابع", text)

    def test_subscription_agree_button_is_preserved(self):
        rows = bot._country_terms_markup("test-id").to_dict()["inline_keyboard"]
        self.assertEqual(rows[0][0]["text"], "أوافق على الشروط وأتابع")
        self.assertEqual(rows[0][0]["callback_data"], "country_agree:test-id")

    def test_proxy_dashboard_uses_the_admin_command_id(self):
        encoded = build_password_hash(str(ADMIN_USER_ID), "unit-test-pepper")
        self.assertTrue(_verify_password(str(ADMIN_USER_ID), encoded, "unit-test-pepper"))
        self.assertFalse(_verify_password("wrong-id", encoded, "unit-test-pepper"))
        self.assertIn("معرّف Telegram", PAGE)
        self.assertIn("معرّف Telegram ليس سرًا", PAGE)


if __name__ == "__main__":
    unittest.main()
