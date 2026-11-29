import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot
from private_actions import TikTokManager, extract_video_ids_from_text, parse_auth_input
from private_section import PrivateSection, SESSION_IDLE_TTL_SECONDS


class FakeCookieJar:
    def __init__(self):
        self.values = {}

    def set(self, name, value, **_kwargs):
        self.values[name] = value

    def clear(self):
        self.values.clear()


class FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self.payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self.payload


class FakeHttpSession:
    def __init__(self, response=None):
        self.headers = {}
        self.cookies = FakeCookieJar()
        self.response = response or FakeResponse({})
        self.get_calls = []
        self.post_calls = []
        self.close = MagicMock()

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self.response

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self.response


class FakeBot:
    def __init__(self):
        self.callback_predicates = []
        self.answer_callback_query = AsyncMock()
        self.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
        self.reply_to = AsyncMock()
        self.edit_message_text = AsyncMock()
        self.delete_message = AsyncMock()

    def callback_query_handler(self, func):
        self.callback_predicates.append(func)
        return lambda handler: handler


class PrivateActionParsingTests(unittest.TestCase):
    def test_cookie_header_keeps_only_tiktok_session_allowlist(self):
        parsed = parse_auth_input(
            "Cookie: sessionid=session-value-123456; sessionid_ss=other-value-123456; "
            "unrelated=not-forwarded; tt_csrf_token=csrf-value"
        )
        self.assertEqual(
            set(parsed["cookies"]),
            {"sessionid", "sessionid_ss", "tt_csrf_token"},
        )
        self.assertNotIn("unrelated", parsed["cookies"])
        self.assertEqual(parsed["count"], 3)

    def test_additional_tiktok_auth_cookies_are_kept_and_unknown_names_filtered(self):
        parsed = parse_auth_input(
            "Cookie: sessionid=session-value-123456; sid_guard=guard-value; "
            "uid_tt=uid-value; passport_csrf_token=csrf-value; "
            "analytics_cookie=not-forwarded"
        )
        self.assertEqual(
            set(parsed["cookies"]),
            {"sessionid", "sid_guard", "uid_tt", "passport_csrf_token", "sessionid_ss"},
        )
        self.assertNotIn("analytics_cookie", parsed["cookies"])

    def test_nested_json_cookie_export_is_filtered(self):
        parsed = parse_auth_input(
            '{"cookies":[{"name":"session_key","value":"abcde12345678901"},'
            '{"name":"analytics_cookie","value":"exclude-me"}]}'
        )
        self.assertEqual(parsed["cookies"]["sessionid"], "abcde12345678901")
        self.assertEqual(parsed["cookies"]["sessionid_ss"], "abcde12345678901")
        self.assertNotIn("analytics_cookie", parsed["cookies"])

    def test_plain_session_id_is_supported_but_invalid_input_fails(self):
        parsed = parse_auth_input("session_value_123456789")
        self.assertEqual(parsed["cookies"]["sessionid"], "session_value_123456789")
        with self.assertRaises(ValueError):
            parse_auth_input("too-short")
        with self.assertRaises(ValueError):
            parse_auth_input("x" * 100_001)

    def test_cookie_header_label_and_individual_cookie_lines_are_supported(self):
        header = parse_auth_input(
            "Cookie Header: SESSIONID=session-value-123456; SID_TT=side-cookie; "
            "analytics_cookie=ignored"
        )
        self.assertEqual(header["cookies"]["sessionid"], "session-value-123456")
        self.assertEqual(header["cookies"]["sid_tt"], "side-cookie")
        self.assertNotIn("analytics_cookie", header["cookies"])

        lines = parse_auth_input(
            "sessionid=session-value-123456\nsessionid_ss=ss-value-123456\n"
            "TT_CSRF_TOKEN=csrf-token"
        )
        self.assertEqual(lines["cookies"]["sessionid_ss"], "ss-value-123456")
        self.assertEqual(lines["cookies"]["tt_csrf_token"], "csrf-token")

    def test_browser_cookie_export_with_parenthesized_header_is_supported(self):
        export = """store-country-sign = placeholder-store-sign
domain=.tiktok.com  path=/  secure=no  httpOnly=yes
tiktok_webapp_theme = light
domain=.www.tiktok.com  path=/  secure=yes  httpOnly=no
Cookie header (name=value; ...):
sessionid=synthetic-session-value-123456; sessionid_ss=synthetic-session-value-123456; sid_tt=synthetic-sid-value; tt_csrf_token=synthetic-csrf; theme=ignored
"""
        parsed = parse_auth_input(export)
        self.assertEqual(parsed["cookies"]["sessionid"], "synthetic-session-value-123456")
        self.assertEqual(parsed["cookies"]["sessionid_ss"], "synthetic-session-value-123456")
        self.assertEqual(parsed["cookies"]["sid_tt"], "synthetic-sid-value")
        self.assertEqual(parsed["cookies"]["tt_csrf_token"], "synthetic-csrf")
        self.assertNotIn("theme", parsed["cookies"])

    def test_labeled_session_id_and_case_varied_json_export_are_supported(self):
        labeled = parse_auth_input("Session ID: labeled-session-123456")
        self.assertEqual(labeled["cookies"]["sessionid"], "labeled-session-123456")

        exported = parse_auth_input(
            '{"Cookies":[{"Name":"SESSIONID","Value":"json-session-123456"}]}'
        )
        self.assertEqual(exported["cookies"]["sessionid"], "json-session-123456")

    def test_extracts_unique_video_ids_and_obeys_limit(self):
        text = (
            "https://www.tiktok.com/@sample/video/1234567890123456789 "
            "1234567890123456789 9876543210987654321"
        )
        self.assertEqual(
            extract_video_ids_from_text(text, limit=1),
            ["1234567890123456789"],
        )
        self.assertEqual(
            extract_video_ids_from_text(text),
            ["1234567890123456789", "9876543210987654321"],
        )

    def test_account_verification_never_returns_email_or_phone(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "message": "success",
                    "data": {
                        "user_id_str": "12345",
                        "username": "sample_user",
                        "screen_name": "Sample",
                        "email": "private@example.invalid",
                        "mobile": "+10000000000",
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            info = manager.get_account_info()
        self.assertTrue(info["valid"])
        self.assertEqual(info["username"], "sample_user")
        self.assertNotIn("email", info)
        self.assertNotIn("phone", info)

    def test_user_info_fallback_accepts_identity_without_success_marker(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {"data": {"user_id": "12345", "username": "sample_user", "email": "private@example.invalid"}}
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            info = manager.get_account_info()
        self.assertTrue(info["valid"])
        self.assertEqual(info["uid"], "12345")
        self.assertEqual(info["username"], "sample_user")
        self.assertNotIn("email", info)
        self.assertNotIn("phone", info)
        self.assertTrue(fake_http.get_calls[0][0].endswith("/passport/web/account/info/"))
        self.assertTrue(fake_http.get_calls[1][0].endswith("/passport/web/user/info/"))

    def test_user_info_fallback_rejects_explicit_api_failure(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {"status_code": 7, "message": "error", "data": {"user_id": "12345"}}
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            info = manager.get_account_info()
        self.assertFalse(info["valid"])

    def test_close_clears_cookie_jar_and_csrf_header(self):
        fake_http = FakeHttpSession()
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager(
                {"sessionid": "session-value-123456", "tt_csrf_token": "csrf-value"}
            )
        self.assertIn("sessionid", fake_http.cookies.values)
        self.assertIn("x-secsdk-csrf-token", fake_http.headers)
        manager.close()
        self.assertEqual(fake_http.cookies.values, {})
        self.assertNotIn("x-secsdk-csrf-token", fake_http.headers)
        fake_http.close.assert_called_once()

    def test_non_json_delete_response_is_failure(self):
        fake_http = FakeHttpSession(FakeResponse(None, text="not-json"))
        fake_http.response.json = MagicMock(side_effect=ValueError("not-json"))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            success, _reason = manager.remove_video("1234567890123456789", "likes")
        self.assertFalse(success)
        self.assertEqual(len(fake_http.post_calls), 1)

    def test_empty_json_delete_response_is_not_reported_as_success(self):
        fake_http = FakeHttpSession(FakeResponse({}))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            success, _reason = manager.remove_video("1234567890123456789", "likes")
        self.assertFalse(success)

    def test_repost_rejection_returns_only_a_safe_numeric_api_code(self):
        fake_http = FakeHttpSession(
            FakeResponse({"status_code": 12345, "status_msg": "synthetic 非ASCII rejection"})
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            success, reason = manager.remove_video("1234567890123456789", "reposts")
        self.assertFalse(success)
        self.assertEqual(reason, "api_code_12345")
        self.assertNotIn("非ASCII", reason)
        self.assertIn("/api/repost/delete/", fake_http.post_calls[0][0])

    def test_non_success_http_status_is_reported_without_body(self):
        fake_http = FakeHttpSession(FakeResponse({}, status_code=403))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            success, reason = manager.remove_video("1234567890123456789", "reposts")
        self.assertFalse(success)
        self.assertEqual(reason, "http_403")

    def test_video_action_logs_only_request_stage_and_safe_api_code(self):
        fake_http = FakeHttpSession(FakeResponse({"status_code": 12345, "status_msg": "private"}))
        session_value = "synthetic-session-secret-not-for-logs"
        video_id = "1234567890123456789"
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": session_value})
            with self.assertLogs("tikwahm.private_actions", level="INFO") as captured:
                success, reason = manager.remove_video(video_id, "reposts")
        self.assertFalse(success)
        self.assertEqual(reason, "api_code_12345")
        logs = "\n".join(captured.output)
        self.assertIn("stage=attempt action=reposts", logs)
        self.assertIn("stage=response action=reposts http_status=200", logs)
        self.assertIn("stage=rejected action=reposts api_code=12345", logs)
        self.assertNotIn(session_value, logs)
        self.assertNotIn(video_id, logs)

    def test_fetch_following_parses_only_minimal_account_fields(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "status_code": 0,
                    "userList": [
                        {
                            "user": {
                                "id": "987654321",
                                "secUid": "synthetic-sec-uid",
                                "uniqueId": "sample_followed",
                                "nickname": "Sample Followed",
                                "email": "must-not-be-returned@example.invalid",
                            }
                        }
                    ],
                    "minCursor": 30,
                    "hasMore": True,
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            result = manager.fetch_following(
                "12345", sec_uid="synthetic-own-sec-uid", count=30, cursor=0
            )
        self.assertEqual(result["users"], [{
            "user_id": "987654321",
            "sec_uid": "synthetic-sec-uid",
            "username": "sample_followed",
            "name": "Sample Followed",
        }])
        self.assertEqual(result["cursor"], 30)
        self.assertTrue(result["has_more"])
        self.assertNotIn("email", result["users"][0])
        self.assertIn("/api/user/list/", fake_http.get_calls[0][0])
        self.assertEqual(fake_http.get_calls[0][1]["params"]["scene"], "21")

    def test_fetch_following_normalizes_string_flags_and_stops_on_stalled_cursor(self):
        for payload, start_cursor in (
            ({"status_code": 0, "userList": [], "minCursor": 30, "hasMore": "false"}, 0),
            ({"status_code": 0, "userList": [], "minCursor": 7, "hasMore": True}, 7),
        ):
            fake_http = FakeHttpSession(FakeResponse(payload))
            with patch("private_actions.requests.Session", return_value=fake_http):
                manager = TikTokManager({"sessionid": "synthetic-session-value"})
                result = manager.fetch_following("12345", count=30, cursor=start_cursor)
            self.assertFalse(result["has_more"])
            self.assertEqual(result["error"], "")
            manager.close()

    def test_unfollow_request_is_mocked_and_logs_no_session_or_target_values(self):
        fake_http = FakeHttpSession(FakeResponse({"status_code": 0, "message": "success"}))
        session_value = "synthetic-session-secret-that-must-not-be-logged"
        target_uid = "987654321"
        target_sec_uid = "synthetic-target-sec-uid"
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": session_value})
            with self.assertLogs("tikwahm.private_actions", level="INFO") as captured:
                success, reason = manager.unfollow_user(
                    {"user_id": target_uid, "sec_uid": target_sec_uid}
                )
        self.assertTrue(success)
        self.assertEqual(reason, "")
        self.assertEqual(len(fake_http.post_calls), 1)
        url, kwargs = fake_http.post_calls[0]
        self.assertIn("/api/commit/follow/user/", url)
        self.assertEqual(kwargs["params"]["type"], "0")
        logs = "\n".join(captured.output)
        for secret_or_identifier in (session_value, target_uid, target_sec_uid):
            self.assertNotIn(secret_or_identifier, logs)
        self.assertIn("stage=attempt action=unfollow", logs)
        self.assertIn("stage=accepted action=unfollow", logs)

    def test_unfollow_does_not_treat_rejection_or_missing_message_as_success(self):
        for payload, expected_reason in (
            ({"status_code": 0, "message": "blocked"}, "rejected"),
            ({"status_code": 0}, "unverified"),
        ):
            fake_http = FakeHttpSession(FakeResponse(payload))
            with patch("private_actions.requests.Session", return_value=fake_http):
                manager = TikTokManager({"sessionid": "synthetic-session-value"})
                success, reason = manager.unfollow_user({"user_id": "987654321"})
            self.assertFalse(success)
            self.assertEqual(reason, expected_reason)
            manager.close()


class PrivateSectionTests(unittest.TestCase):
    def setUp(self):
        self.fake_bot = FakeBot()
        self.sent_rich = AsyncMock()
        self.section = PrivateSection(
            self.fake_bot,
            bot.types,
            self.sent_rich,
            lambda user: getattr(user, "language_code", "ar"),
        )
        self.user = SimpleNamespace(id=321, language_code="ar", first_name="Test")
        self.private_message = SimpleNamespace(
            chat=SimpleNamespace(id=321, type="private"),
            from_user=self.user,
            message_id=654,
            text="",
        )

    def tearDown(self):
        for handle in self.section.expiry_handles.values():
            handle.cancel()

    def run_async(self, awaitable):
        return asyncio.run(awaitable)

    def call(self, data, chat_type="private"):
        return SimpleNamespace(
            id="callback-1",
            data=data,
            from_user=self.user,
            message=SimpleNamespace(
                chat=SimpleNamespace(id=321, type=chat_type), message_id=777
            ),
        )

    def test_only_private_namespace_is_registered(self):
        self.assertEqual(len(self.fake_bot.callback_predicates), 1)
        predicate = self.fake_bot.callback_predicates[0]
        self.assertTrue(predicate(SimpleNamespace(data="private:connect")))
        self.assertFalse(predicate(SimpleNamespace(data="menu:private")))

    def test_consent_notice_explains_server_processing_and_memory_storage(self):
        self.run_async(self.section.callback(self.call("private:connect")))
        notice = self.fake_bot.send_message.await_args.kwargs["text"]
        self.assertIn("خادم بوت TikWahm", notice)
        self.assertIn("ذاكرة هذه العملية فقط", notice)
        self.assertIn("قد يعالجها أو يحتفظ بها", notice)
        buttons = self.fake_bot.send_message.await_args.kwargs["reply_markup"]
        self.assertTrue(any(
            button.callback_data == "private:consent"
            for row in buttons.keyboard for button in row
        ))

    def test_session_prompt_lists_copy_paste_formats_after_consent(self):
        self.run_async(self.section.callback(self.call("private:connect")))
        self.run_async(self.section.callback(self.call("private:consent")))
        prompt = self.fake_bot.send_message.await_args.kwargs["text"]
        for label in ("Session ID", "Cookie", "name=value", "JSON"):
            self.assertIn(label, prompt)

    def test_group_callback_cannot_start_session_flow(self):
        self.run_async(
            self.section.callback(self.call("private:connect", chat_type="group"))
        )
        self.assertNotIn(self.user.id, self.section.pending_sessions)
        self.fake_bot.send_message.assert_not_awaited()
        self.fake_bot.answer_callback_query.assert_awaited_once()

    def test_session_message_is_deleted_before_verification_and_pii_is_not_shown(self):
        self.section.pending_sessions[self.user.id] = self.section._now() + 60
        fake_manager = MagicMock()
        fake_manager.get_account_info.return_value = {
            "valid": True,
            "uid": "12345",
            "username": "sample_user",
            "name": "Sample",
            "email": "must-not-show@example.invalid",
            "phone": "must-not-show",
        }
        with patch(
            "private_section.parse_auth_input",
            return_value={"cookies": {"sessionid": "fake-session"}, "count": 1},
        ), patch("private_section.TikTokManager", return_value=fake_manager) as manager_ctor:
            self.run_async(self.section.handle_message(self.private_message, "private-session-input"))
        self.fake_bot.delete_message.assert_awaited_once_with(321, 654)
        self.assertIn(self.user.id, self.section.user_sessions)
        manager_ctor.assert_called_once()
        result_text = self.fake_bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("@sample_user", result_text)
        self.assertNotIn("must-not-show", result_text)
        fake_manager.close.assert_not_called()
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_group_session_input_is_not_parsed(self):
        self.section.pending_sessions[self.user.id] = self.section._now() + 60
        group_message = SimpleNamespace(
            chat=SimpleNamespace(id=-999, type="group"),
            from_user=self.user,
            message_id=700,
        )
        with patch("private_section.parse_auth_input") as parse:
            handled = self.run_async(self.section.handle_message(group_message, "secret-input"))
        self.assertTrue(handled)
        parse.assert_not_called()
        self.assertNotIn(self.user.id, self.section.user_sessions)

    def test_export_document_without_consent_is_not_downloaded(self):
        self.fake_bot.get_file = AsyncMock()
        self.fake_bot.download_file = AsyncMock()
        document_message = SimpleNamespace(
            chat=SimpleNamespace(id=321, type="private"),
            from_user=self.user,
            message_id=701,
            document=SimpleNamespace(
                file_id="synthetic-file-id",
                file_name="synthetic-export.txt",
                mime_type="text/plain",
                file_size=100,
            ),
        )
        handled = self.run_async(self.section.handle_document(document_message))
        self.assertTrue(handled)
        self.fake_bot.get_file.assert_not_awaited()
        self.fake_bot.download_file.assert_not_awaited()
        notice = self.fake_bot.reply_to.await_args.args[1]
        self.assertIn("لم أحمّل هذا الملف", notice)

    def test_synthetic_export_document_is_verified_only_after_consent(self):
        export = (
            "store-country-sign = placeholder-store-sign\n"
            "domain=.tiktok.com  path=/  secure=no  httpOnly=yes\n"
            "Cookie header (name=value; ...):\n"
            "sessionid=synthetic-session-value-123456; "
            "sessionid_ss=synthetic-session-value-123456; "
            "sid_tt=synthetic-sid-value; tt_csrf_token=synthetic-csrf; theme=ignored"
        )
        self.fake_bot.get_file = AsyncMock(
            return_value=SimpleNamespace(file_path="synthetic/export.txt")
        )
        self.fake_bot.download_file = AsyncMock(return_value=export.encode("utf-8"))
        self.section.pending_sessions[self.user.id] = self.section._now() + 60
        document_message = SimpleNamespace(
            chat=SimpleNamespace(id=321, type="private"),
            from_user=self.user,
            message_id=702,
            document=SimpleNamespace(
                file_id="synthetic-file-id",
                file_name="synthetic-export.txt",
                mime_type="text/plain",
                file_size=len(export.encode("utf-8")),
            ),
        )
        fake_manager = MagicMock()
        fake_manager.get_account_info.return_value = {
            "valid": True,
            "uid": "12345",
            "username": "sample_user",
            "name": "Sample",
        }
        with patch("private_section.TikTokManager", return_value=fake_manager) as manager_ctor:
            handled = self.run_async(self.section.handle_document(document_message))
        self.assertTrue(handled)
        self.fake_bot.get_file.assert_awaited_once_with("synthetic-file-id")
        self.fake_bot.download_file.assert_awaited_once_with("synthetic/export.txt")
        fake_manager.get_account_info.assert_called_once()
        self.assertIn(self.user.id, self.section.user_sessions)
        self.assertEqual(
            manager_ctor.call_args.args[0]["sessionid"],
            "synthetic-session-value-123456",
        )
        self.fake_bot.delete_message.assert_awaited_once_with(321, 702)
        self.assertIn("@sample_user", self.fake_bot.edit_message_text.await_args.kwargs["text"])
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_group_export_document_is_not_downloaded(self):
        self.fake_bot.get_file = AsyncMock()
        self.fake_bot.download_file = AsyncMock()
        self.section.pending_sessions[self.user.id] = self.section._now() + 60
        document_message = SimpleNamespace(
            chat=SimpleNamespace(id=-999, type="group"),
            from_user=self.user,
            message_id=703,
            document=SimpleNamespace(
                file_id="synthetic-file-id",
                file_name="synthetic-export.txt",
                mime_type="text/plain",
                file_size=100,
            ),
        )
        handled = self.run_async(self.section.handle_document(document_message))
        self.assertTrue(handled)
        self.fake_bot.get_file.assert_not_awaited()
        self.fake_bot.download_file.assert_not_awaited()
        self.assertIn("المحادثة الخاصة", self.fake_bot.reply_to.await_args.args[1])

    def test_count_input_only_creates_confirmation_without_deleting(self):
        manager = SimpleNamespace(close=MagicMock())
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"username": "sample_user"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }
        self.section.pending_counts[self.user.id] = {
            "mode": "likes",
            "expires_at": self.section._now() + 60,
        }
        handled = self.run_async(self.section.handle_message(self.private_message, "٣"))
        self.assertTrue(handled)
        self.assertEqual(len(self.section.confirmations), 1)
        confirmation = next(iter(self.section.confirmations.values()))
        self.assertEqual(confirmation["count"], 3)
        self.assertEqual(confirmation["mode"], "likes")
        text = self.fake_bot.send_message.await_args.kwargs["text"]
        self.assertIn("3", text)
        self.assertIn("تأكيد", text)

    def test_confirm_button_starts_mocked_cleanup_only_after_confirmation(self):
        manager = MagicMock()
        manager.get_sec_uid.return_value = "sec-id"
        manager.fetch_videos.return_value = {
            "ids": ["1234567890123456789"],
            "cursor": 0,
            "has_more": False,
        }
        manager.remove_video.return_value = (True, "")
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"uid": "12345", "username": "sample_user"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }
        self.section.confirmations["one-time-token"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "mode": "likes",
            "count": 1,
            "expires_at": self.section._now() + 60,
        }

        async def run_flow():
            await self.section.callback(self.call("private:confirm:one-time-token"))
            await self.section.active_tasks[self.user.id]

        self.run_async(run_flow())
        manager.remove_video.assert_called_once_with("1234567890123456789", "likes")
        self.assertNotIn(self.user.id, self.section.active_tasks)
        self.assertTrue(self.fake_bot.edit_message_text.await_count >= 1)
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_failed_mocked_repost_shows_safe_reason_in_summary(self):
        manager = MagicMock()
        manager.get_sec_uid.return_value = "synthetic-sec-id"
        manager.fetch_videos.return_value = {
            "ids": ["1234567890123456789"],
            "cursor": 0,
            "has_more": False,
        }
        manager.remove_video.return_value = (False, "api_code_12345")
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"uid": "12345", "username": "sample_user"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }
        self.section.confirmations["synthetic-confirm-token"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "mode": "reposts",
            "count": 1,
            "expires_at": self.section._now() + 60,
        }

        async def run_flow():
            await self.section.callback(self.call("private:confirm:synthetic-confirm-token"))
            await self.section.active_tasks[self.user.id]

        self.run_async(run_flow())
        manager.remove_video.assert_called_once_with("1234567890123456789", "reposts")
        summary = self.fake_bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("API `12345`", summary)
        self.assertIn("تحقق من إعادة النشر", summary)
        self.assertNotIn("status_msg", summary)
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_following_selection_requires_explicit_confirmation_before_unfollow(self):
        manager = MagicMock()
        manager.get_sec_uid.return_value = "synthetic-own-sec-uid"
        selected_account = {
            "user_id": "987654321",
            "sec_uid": "synthetic-followed-sec-uid",
            "username": "sample_followed",
            "name": "Sample Followed",
        }
        manager.fetch_following.return_value = {
            "users": [selected_account],
            "cursor": 0,
            "has_more": False,
            "error": "",
        }
        manager.unfollow_user.return_value = (True, "")
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"uid": "12345", "username": "sample_user"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }

        async def run_flow():
            await self.section.callback(self.call("private:following"))
            self.assertEqual(manager.unfollow_user.call_count, 0)
            list_markup = self.fake_bot.send_message.await_args.kwargs["reply_markup"]
            toggle_data = next(
                button.callback_data
                for row in list_markup.keyboard for button in row
                if button.callback_data.startswith("private:following:toggle:")
            )
            await self.section.callback(self.call(toggle_data))
            self.assertEqual(manager.unfollow_user.call_count, 0)
            token = toggle_data.split(":")[3]
            await self.section.callback(self.call(f"private:following:review:{token}"))
            self.assertEqual(manager.unfollow_user.call_count, 0)
            confirmation = self.fake_bot.send_message.await_args_list[-1].kwargs
            self.assertIn("@sample_followed", confirmation["text"])
            confirm_button = next(
                button
                for row in confirmation["reply_markup"].keyboard for button in row
                if button.callback_data.startswith("private:confirm:")
            )
            self.assertIn("تأكيد إلغاء المتابعة", confirm_button.text)
            await self.section.callback(self.call(confirm_button.callback_data))
            await self.section.active_tasks[self.user.id]

        self.run_async(run_flow())
        manager.unfollow_user.assert_called_once_with(selected_account)
        summary = self.fake_bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("أعاد TikTok نجاح 1 من طلبات إلغاء المتابعة", summary)
        self.assertIn("تحقق من الحالة داخل TikTok", summary)
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_following_next_stops_when_cursor_does_not_advance(self):
        manager = MagicMock()
        manager.get_sec_uid.return_value = "synthetic-own-sec-uid"
        manager.fetch_following.return_value = {
            "users": [], "cursor": 0, "has_more": True, "error": ""
        }
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"uid": "12345", "username": "sample_user"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }
        self.section.following_actions["stalled-token"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "items": [
                {"user_id": str(index), "username": f"sample_{index}", "name": f"Sample {index}"}
                for index in range(10)
            ],
            "selected": set(),
            "cursor": 0,
            "has_more": True,
            "page": 0,
            "expires_at": self.section._now() + 60,
        }

        self.run_async(self.section.callback(self.call("private:following:next:stalled-token")))

        self.assertFalse(self.section.following_actions["stalled-token"]["has_more"])
        self.assertEqual(self.section.following_actions["stalled-token"]["page"], 0)
        manager.fetch_following.assert_called_once()
        self.assertTrue(self.fake_bot.answer_callback_query.await_args.kwargs["show_alert"])
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_logout_clears_memory_session_and_closes_manager(self):
        manager = MagicMock()
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"username": "sample_user"},
            "expires_at": self.section._now() + 60,
        }
        self.run_async(self.section.callback(self.call("private:logout")))
        self.assertNotIn(self.user.id, self.section.user_sessions)
        manager.close.assert_called_once()

    def test_idle_expiration_clears_session_and_closes_manager(self):
        manager = MagicMock()
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {},
            "expires_at": 0,
        }
        self.section._expire_session(self.user.id, manager)
        self.assertNotIn(self.user.id, self.section.user_sessions)
        manager.close.assert_called_once()


class MainBotIntegrationTests(unittest.TestCase):
    def test_private_menu_routes_to_private_section(self):
        user = SimpleNamespace(id=123, language_code="ar")
        with patch.object(bot.PRIVATE_SECTION, "send_menu", new_callable=AsyncMock) as send_menu:
            asyncio.run(bot._send_menu_section(123, user, "private"))
        send_menu.assert_awaited_once()
        self.assertEqual(send_menu.await_args.args[:2], (123, user))

    def test_document_handler_routes_to_private_section(self):
        message = SimpleNamespace(document=SimpleNamespace(file_id="synthetic-file-id"))
        with patch.object(bot.PRIVATE_SECTION, "handle_document", new_callable=AsyncMock) as handle:
            asyncio.run(bot.handle_private_section_document(message))
        handle.assert_awaited_once_with(message)

    def test_admin_command_comparison_handles_arabic_message_text(self):
        message = SimpleNamespace(
            text="رسالة عربية",
            from_user=SimpleNamespace(id=987654321, language_code="ar"),
            chat=SimpleNamespace(id=987654321, type="private"),
            message_id=1,
        )
        with patch.object(bot, "ADMIN_PANEL_COMMAND", "synthetic-admin-command"), patch.object(
            bot.PRIVATE_SECTION, "handle_message", new_callable=AsyncMock, return_value=True
        ) as handle:
            asyncio.run(bot.handle_username_message(message))
        handle.assert_awaited_once_with(message, "رسالة عربية")

    def test_constant_time_text_compare_accepts_unicode(self):
        self.assertTrue(bot._constant_time_text_compare("نص تجريبي", "نص تجريبي"))
        self.assertFalse(bot._constant_time_text_compare("نص تجريبي", "command"))

    def test_docker_image_copies_private_modules(self):
        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
        content = dockerfile.read_text(encoding="utf-8")
        self.assertIn("COPY private_actions.py ./private_actions.py", content)
        self.assertIn("COPY private_section.py ./private_section.py", content)


if __name__ == "__main__":
    unittest.main()
