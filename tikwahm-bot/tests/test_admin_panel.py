import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from admin_panel import (
    AdminPanel,
    LEGACY_SUBSCRIPTION_CHECK_CALLBACK,
    SUBSCRIPTION_CHECK_CALLBACK,
    validate_storage,
)
from telebot import types


class FakeBot:
    def __init__(self):
        self.sent = []
        self.replies = []
        self.member_status = "left"
        self.callback_handler = None
        self.member_calls = []
        self.answers = []

    def callback_query_handler(self, func):
        def register(handler):
            self.callback_handler = (func, handler)
            return handler
        return register

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=len(self.sent))

    async def reply_to(self, message, text):
        self.replies.append(text)

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls.append((chat_id, user_id))
        return SimpleNamespace(status=self.member_status, is_member=False)

    async def get_chat(self, chat_id):
        return SimpleNamespace(id=-100123456789, type="channel", title="Channel", username="sample")

    async def get_me(self):
        return SimpleNamespace(id=9001)

    async def answer_callback_query(self, *args, **kwargs):
        self.answers.append((args, kwargs))
        return True

    async def edit_message_text(self, **kwargs):
        return True

    async def send_document(self, **kwargs):
        self.sent.append(kwargs)
        return True


class AdminPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = FakeBot()
        self.path = str(Path(self.tmp.name) / "admin.json")
        self.panel = AdminPanel(
            self.bot,
            types,
            admin_user_id=5653088167,
            storage_path=self.path,
        )
        await self.panel.initialize()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_storage_survives_reload_and_vip_expires(self):
        await self.panel.track_user(SimpleNamespace(id=1001, first_name="User", username="user"))
        self.panel.state["vip_duration_days"] = 1
        await self.panel._persist(self.panel.state)
        await self.panel._grant_vip("1001", at=1_000)
        self.assertTrue(self.panel.is_vip(1001, now=1_001))
        self.assertFalse(self.panel.is_vip(1001, now=1_000 + 86401))

        reloaded = AdminPanel(self.bot, types, storage_path=self.path)
        await reloaded.initialize()
        self.assertIn("1001", reloaded.state["users"])
        self.assertEqual(reloaded.state["vip_duration_days"], 1)
        self.assertTrue(reloaded.is_vip("1001", now=2_000))

    async def test_add_all_and_clear_all_only_change_vip_records(self):
        await self.panel.track_user(SimpleNamespace(id=2001, first_name="A", username="a"))
        await self.panel.track_user(SimpleNamespace(id=2002, first_name="B", username="b"))
        count = await self.panel._add_all_vip()
        self.assertEqual(count, 2)
        self.assertEqual(self.panel._vip_count(), 2)
        cleared = await self.panel._clear_all_vip()
        self.assertEqual(cleared, 2)
        self.assertEqual(self.panel._vip_count(), 0)
        self.assertEqual(set(self.panel.state["users"]), {"2001", "2002"})

    async def test_channel_gate_rejects_non_member_and_accepts_member(self):
        self.panel.state["required_channels"] = [{
            "chat_id": "-100123456789",
            "title": "Channel",
            "username": "sample",
            "link": "https://t.me/sample",
        }]
        self.panel.state["required_enabled"] = True
        self.bot.member_status = "left"
        subscribed, missing = await self.panel.check_membership(333, refresh=True)
        self.assertFalse(subscribed)
        self.assertEqual(len(missing), 1)
        self.bot.member_status = "member"
        subscribed, missing = await self.panel.check_membership(333, refresh=True)
        self.assertTrue(subscribed)
        self.assertEqual(missing, [])

    async def test_gate_shows_channel_title_and_uses_separate_subscription_callback(self):
        markup = self.panel._gate_markup([{
            "chat_id": "-100123456789",
            "title": "أمن اليمن",
            "username": "Yemen_Sec",
            "link": "https://t.me/Yemen_Sec",
        }]).to_dict()["inline_keyboard"]
        self.assertEqual(markup[0][0]["text"], "الاشتراك في أمن اليمن")
        self.assertEqual(markup[1][0]["callback_data"], SUBSCRIPTION_CHECK_CALLBACK)
        admin_callback_filter = self.bot.callback_handler[0]
        self.assertFalse(admin_callback_filter(SimpleNamespace(
            data=LEGACY_SUBSCRIPTION_CHECK_CALLBACK
        )))

    async def test_subscription_check_forces_fresh_telegram_membership_lookup(self):
        self.panel.state["required_channels"] = [{
            "chat_id": "-100123456789",
            "title": "أمن اليمن",
            "username": "Yemen_Sec",
            "link": "https://t.me/Yemen_Sec",
        }]
        self.panel.state["required_enabled"] = True
        self.panel.membership_cache[("333", "-100123456789")] = (
            10**12, False, False
        )
        self.bot.member_status = "member"
        call = SimpleNamespace(
            id="check-1",
            data=SUBSCRIPTION_CHECK_CALLBACK,
            from_user=SimpleNamespace(id=333, first_name="User", username="user"),
            message=SimpleNamespace(
                message_id=22,
                chat=SimpleNamespace(id=333, type="private"),
            ),
        )
        verified = await self.panel.handle_subscription_check(call)
        self.assertTrue(verified)
        self.assertEqual(self.bot.member_calls, [("-100123456789", 333)])
        self.assertEqual(self.bot.answers[0][0], ("check-1",))

    async def test_failed_live_subscription_check_reprompts_with_actual_status(self):
        self.panel.state["required_channels"] = [{
            "chat_id": "-100123456789",
            "title": "أمن اليمن",
            "username": "Yemen_Sec",
            "link": "https://t.me/Yemen_Sec",
        }]
        self.panel.state["required_enabled"] = True
        self.bot.member_status = "left"
        call = SimpleNamespace(
            id="check-2",
            data=SUBSCRIPTION_CHECK_CALLBACK,
            from_user=SimpleNamespace(id=334, first_name="User", username="user"),
            message=SimpleNamespace(
                message_id=23,
                chat=SimpleNamespace(id=334, type="private"),
            ),
        )
        verified = await self.panel.handle_subscription_check(call)
        self.assertFalse(verified)
        self.assertEqual(self.bot.member_calls, [("-100123456789", 334)])
        self.assertIn("اشترك في القنوات", self.bot.sent[0]["text"])
        self.assertEqual(
            self.bot.sent[0]["reply_markup"].to_dict()["inline_keyboard"][0][0]["text"],
            "الاشتراك في أمن اليمن",
        )

    async def test_vip_trial_is_configurable_persistent_and_single_use(self):
        self.panel.state["vip_trial_enabled"] = True
        self.panel.state["vip_trial_days"] = 5
        self.assertTrue(self.panel.vip_trial_available(444))
        result = await self.panel.claim_vip_trial(444, at=1_000)
        self.assertEqual(result["status"], "started")
        self.assertEqual(result["days"], 5)
        self.assertEqual(result["expires_at"], 1_000 + 5 * 86400)
        self.assertTrue(self.panel.is_vip(444, now=1_001))
        self.assertFalse(self.panel.vip_trial_available(444, now=1_001))
        expired_retry = await self.panel.claim_vip_trial(
            444, at=1_000 + 5 * 86400 + 1
        )
        self.assertEqual(expired_retry["status"], "already_claimed")

        reloaded = AdminPanel(self.bot, types, storage_path=self.path)
        await reloaded.initialize()
        self.assertEqual(reloaded.state["vip_trial_days"], 5)
        self.assertIn("444", reloaded.state["vip_trial_claimed"])

    async def test_admin_can_set_trial_length_toggle_it_and_merge_private_section(self):
        admin = SimpleNamespace(
            id=5653088167,
            first_name="Admin",
            username="admin",
        )
        admin_chat = SimpleNamespace(id=5653088167, type="private")
        open_trial_settings = SimpleNamespace(
            id="trial-settings",
            data="adminpanel:vip:trial:duration",
            from_user=admin,
            message=SimpleNamespace(message_id=22, chat=admin_chat),
        )
        await self.panel.handle_callback(open_trial_settings)
        message = SimpleNamespace(from_user=admin, chat=admin_chat, text="14")
        self.assertTrue(await self.panel.handle_message(message, "14"))
        self.assertEqual(self.panel.state["vip_trial_days"], 14)

        toggle_trial = SimpleNamespace(
            id="trial-toggle",
            data="adminpanel:vip:trial:toggle",
            from_user=admin,
            message=SimpleNamespace(message_id=23, chat=admin_chat),
        )
        await self.panel.handle_callback(toggle_trial)
        self.assertTrue(self.panel.state["vip_trial_enabled"])

        toggle_private = SimpleNamespace(
            id="private-toggle",
            data="adminpanel:vip:private_toggle",
            from_user=admin,
            message=SimpleNamespace(message_id=24, chat=admin_chat),
        )
        await self.panel.handle_callback(toggle_private)
        self.assertTrue(self.panel.private_section_is_vip())

    async def test_admin_command_is_restricted_to_configured_user(self):
        message = SimpleNamespace(
            text="/admin",
            from_user=SimpleNamespace(id=55, first_name="Other", username="other"),
            chat=SimpleNamespace(id=55, type="private"),
        )
        handled = await self.panel.handle_message(message, "/admin")
        self.assertTrue(handled)
        self.assertIn("غير مصرح", self.bot.replies[0])

    async def test_import_validation_rejects_unknown_version_and_unsafe_links(self):
        with self.assertRaises(ValueError):
            validate_storage({"version": 2})
        unsafe = {
            "version": 1,
            "users": {},
            "vip": {},
            "required_channels": [{
                "chat_id": "-100123456789",
                "title": "Channel",
                "username": "sample",
                "link": "http://example.com",
            }],
            "required_enabled": True,
            "vip_duration_days": 30,
        }
        with self.assertRaises(ValueError):
            validate_storage(unsafe)

    async def test_json_export_sends_private_storage_document(self):
        await self.panel.track_user(SimpleNamespace(id=4001, first_name="Export", username="export"))
        call = SimpleNamespace(
            id="callback-1",
            data="adminpanel:storage:export",
            from_user=SimpleNamespace(id=5653088167, first_name="Admin"),
            message=SimpleNamespace(
                message_id=22,
                chat=SimpleNamespace(id=5653088167, type="private"),
            ),
        )
        await self.panel.handle_callback(call)
        self.assertEqual(len(self.bot.sent), 1)
        sent = self.bot.sent[0]
        self.assertEqual(sent["chat_id"], 5653088167)
        self.assertEqual(sent["document"].file_name, "tikwahm-storage.json")


if __name__ == "__main__":
    unittest.main()
