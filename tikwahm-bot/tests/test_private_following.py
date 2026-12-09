import asyncio
import os
import sys
from threading import Event
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from private_actions import TikTokManager
from private_section import PrivateSection
from telebot import types


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class FakeBot:
    def __init__(self):
        self.answer_callback_query = AsyncMock()
        self.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))

    def callback_query_handler(self, func):
        return lambda handler: handler


class PrivateFollowingTests(unittest.IsolatedAsyncioTestCase):
    def manager(self):
        manager = object.__new__(TikTokManager)
        manager._closed = False
        manager.session = SimpleNamespace(
            get=MagicMock(),
            post=MagicMock(),
        )
        return manager

    def test_fetch_following_sanitizes_accounts_and_advances_cursor(self):
        manager = self.manager()
        manager.session.get.return_value = FakeResponse({
            "status_code": 0,
            "userList": [
                {"user": {"id": "100", "secUid": "sec-100", "uniqueId": "sample_user", "nickname": "Sample"}},
                {"user": {"id": "100", "secUid": "sec-100", "uniqueId": "sample_user", "nickname": "Duplicate"}},
                {"user": {"id": "200", "uniqueId": "bad name", "nickname": "Invalid"}},
            ],
            "minCursor": 30,
            "hasMore": True,
        })

        result = manager.fetch_following("owner-1", sec_uid="owner-sec", count=30, cursor=0)

        self.assertEqual(result["error"], "")
        self.assertEqual(len(result["users"]), 1)
        self.assertEqual(result["users"][0]["username"], "sample_user")
        self.assertEqual(result["cursor"], 30)
        self.assertTrue(result["has_more"])
        args, kwargs = manager.session.get.call_args
        url = args[0]
        self.assertTrue(url.endswith("/api/user/list/"))
        self.assertEqual(kwargs["params"]["secUid"], "owner-sec")
        self.assertEqual(kwargs["params"]["count"], 30)

    def test_unfollow_requires_a_target_and_accepts_only_explicit_success(self):
        manager = self.manager()
        self.assertEqual(manager.unfollow_user({}), (False, "invalid_request"))
        manager.session.post.assert_not_called()

        manager.session.post.return_value = FakeResponse({"status_code": 0, "message": "success"})
        sec_uid = "MS4wLjABAAAA-sec-123"
        ok, reason = manager.unfollow_user({"user_id": "123", "sec_uid": sec_uid})
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        manager.session.post.assert_called_once()
        self.assertTrue(manager.session.post.call_args.args[0].endswith("/api/commit/follow/user/"))
        request = manager.session.post.call_args.kwargs
        self.assertEqual(request["params"], {
            "aid": "1988", "type": "0", "sec_user_id": sec_uid, "user_id": "123"
        })
        self.assertEqual(request["data"], request["params"])
        self.assertEqual(request["timeout"], 10)

        manager.session.post.return_value = FakeResponse({"status_code": 0, "message": ""})
        ok, _reason = manager.unfollow_user({"user_id": "123"})
        self.assertFalse(ok)

        calls_before_invalid_targets = manager.session.post.call_count
        for invalid_target in (
            {"user_id": "not-numeric"},
            {"sec_uid": "12345"},
            {"user_id": "1", "sec_uid": "bad sec uid"},
        ):
            with self.subTest(target=invalid_target):
                self.assertEqual(manager.unfollow_user(invalid_target), (False, "invalid_request"))
        self.assertEqual(manager.session.post.call_count, calls_before_invalid_targets)

    async def test_private_section_matches_reference_and_has_requested_buttons(self):
        bot = FakeBot()
        rich_send = AsyncMock()
        section = PrivateSection(bot, types, rich_send, lambda _user: "ar")
        user = SimpleNamespace(id=42, first_name="Tester")

        await section.send_menu(42, user, language="ar")

        rich_send.assert_not_awaited()
        sent = bot.send_message.await_args.kwargs
        self.assertIn("مرحباً بك في القسم الخاص", sent["text"])
        self.assertIn(
            "يمكنك من خلال هذا القسم التحكم الكامل بحسابك بسهولة وأمان، واستخدام أدوات الإدارة والخدمات المرتبطة بالحساب.",
            sent["text"],
        )
        self.assertIn("استخدم الأزرار بالأسفل للوصول إلى الخدمات المتاحة.", sent["text"])
        keyboard = sent["reply_markup"].to_dict()["inline_keyboard"]
        self.assertEqual(
            [[button["text"] for button in row] for row in keyboard],
            [["إزالة الريبوستات 🔄", "إلغاء المتابعة 👥"], ["عرض الحسابات"], ["رجوع ↩️"]],
        )

    async def test_private_section_english_menu_has_a_keyboard(self):
        bot = FakeBot()
        rich_send = AsyncMock()
        section = PrivateSection(bot, types, rich_send, lambda _user: "en")
        await section.send_menu(42, SimpleNamespace(id=42), language="en")
        rich_send.assert_not_awaited()
        self.assertIsNotNone(bot.send_message.await_args.kwargs["reply_markup"])
        self.assertIn(
            "Welcome to the private section",
            bot.send_message.await_args.kwargs["text"],
        )

    async def test_unfollow_request_runs_only_after_explicit_confirmation(self):
        bot = FakeBot()
        section = PrivateSection(bot, types, AsyncMock(), lambda _user: "ar")
        manager = SimpleNamespace(unfollow_user=MagicMock(return_value=(True, "")))
        account = {"user_id": "55", "sec_uid": "sec-55", "username": "sample"}
        section.user_sessions[42] = {
            "manager": manager,
            "info": {"uid": "owner-42", "username": "owner"},
            "expires_at": section._now() + 300,
        }
        section.following_actions["token"] = {
            "user_id": 42,
            "chat_id": 42,
            "manager": manager,
            "users": [account],
            "cursor": 0,
            "has_more": False,
            "page": 0,
            "busy": False,
            "expires_at": section._now() + 300,
        }
        user = SimpleNamespace(id=42, first_name="Tester")
        chat = SimpleNamespace(id=42, type="private")

        confirmation = SimpleNamespace(
            id="confirm-before-select",
            data="private:following:confirm:token:0",
            from_user=user,
            message=SimpleNamespace(message_id=11, chat=chat),
        )
        await section.callback(confirmation)
        manager.unfollow_user.assert_not_called()

        selection = SimpleNamespace(
            id="select",
            data="private:following:select:token:0",
            from_user=user,
            message=SimpleNamespace(message_id=10, chat=chat),
        )
        await section.callback(selection)
        manager.unfollow_user.assert_not_called()

        confirmation.id = "confirm"
        confirmation.message.message_id = 12
        await section.callback(confirmation)
        manager.unfollow_user.assert_called_once_with(account)
        section._cancel_expiry(42)

    async def test_confirmation_is_bound_to_the_latest_selected_account(self):
        bot = FakeBot()
        section = PrivateSection(bot, types, AsyncMock(), lambda _user: "ar")
        manager = SimpleNamespace(unfollow_user=MagicMock(return_value=(True, "")))
        users = [
            {"user_id": "55", "sec_uid": "MS4wLjABAAAA-sec-55", "username": "first"},
            {"user_id": "66", "sec_uid": "MS4wLjABAAAA-sec-66", "username": "second"},
        ]
        section.user_sessions[42] = {
            "manager": manager,
            "info": {"uid": "owner-42", "username": "owner"},
            "expires_at": section._now() + 300,
        }
        section.following_actions["token"] = {
            "user_id": 42,
            "chat_id": 42,
            "manager": manager,
            "users": users,
            "cursor": 0,
            "has_more": False,
            "page": 0,
            "busy": False,
            "pending_unfollow": None,
            "expires_at": section._now() + 300,
        }
        user = SimpleNamespace(id=42, first_name="Tester")
        chat = SimpleNamespace(id=42, type="private")

        def make_call(data, callback_id):
            return SimpleNamespace(
                id=callback_id,
                data=data,
                from_user=user,
                message=SimpleNamespace(message_id=20, chat=chat),
            )

        await section.callback(make_call("private:following:select:token:0", "select-first"))
        await section.callback(make_call("private:following:select:token:1", "select-second"))
        await section.callback(make_call("private:following:confirm:token:0", "confirm-stale"))
        manager.unfollow_user.assert_not_called()

        await section.callback(make_call("private:following:confirm:token:1", "confirm-current"))
        manager.unfollow_user.assert_called_once_with(users[1])
        section._cancel_expiry(42)

    async def test_duplicate_confirm_is_rejected_while_unfollow_request_is_running(self):
        bot = FakeBot()
        section = PrivateSection(bot, types, AsyncMock(), lambda _user: "ar")
        started = Event()
        release = Event()

        def slow_unfollow(_account):
            started.set()
            release.wait(timeout=2)
            return True, ""

        manager = SimpleNamespace(unfollow_user=MagicMock(side_effect=slow_unfollow))
        account = {"user_id": "55", "sec_uid": "MS4wLjABAAAA-sec-55", "username": "sample"}
        section.user_sessions[42] = {
            "manager": manager,
            "info": {"uid": "owner-42", "username": "owner"},
            "expires_at": section._now() + 300,
        }
        section.following_actions["token"] = {
            "user_id": 42,
            "chat_id": 42,
            "manager": manager,
            "users": [account],
            "cursor": 0,
            "has_more": False,
            "page": 0,
            "busy": False,
            "pending_unfollow": None,
            "expires_at": section._now() + 300,
        }
        user = SimpleNamespace(id=42, first_name="Tester")
        chat = SimpleNamespace(id=42, type="private")
        selection = SimpleNamespace(
            id="select", data="private:following:select:token:0", from_user=user,
            message=SimpleNamespace(message_id=30, chat=chat),
        )
        confirmation = SimpleNamespace(
            id="confirm", data="private:following:confirm:token:0", from_user=user,
            message=SimpleNamespace(message_id=31, chat=chat),
        )
        await section.callback(selection)
        first_request = asyncio.create_task(section.callback(confirmation))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1.0))
            duplicate = SimpleNamespace(
                id="confirm-again", data=confirmation.data, from_user=user,
                message=confirmation.message,
            )
            await section.callback(duplicate)
            manager.unfollow_user.assert_called_once_with(account)
        finally:
            release.set()
            await first_request


if __name__ == "__main__":
    unittest.main()
