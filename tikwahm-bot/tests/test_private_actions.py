import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import requests

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot
from private_actions import TikTokManager, extract_video_ids_from_text, parse_auth_input
from private_section import (
    MAX_REPOST_CATALOG_ITEMS,
    MAX_REPOST_CATALOG_PAGES,
    PrivateSection,
    SESSION_IDLE_TTL_SECONDS,
)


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
        self.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=901))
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

    def test_full_tiktok_cookie_export_retains_all_supported_names(self):
        names = (
            "sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt",
            "uid_tt_ss", "sid_ucp_v1", "ssid_ucp_v1", "tt_chain_token",
            "tt_csrf_token", "msToken", "ttwid", "odin_tt", "d_ticket",
            "cmpl_token", "g_state", "last_login_method", "multi_sids",
            "perf_feed_cache", "s_v_web_id", "store-country-code",
            "store-country-code-src", "store-country-sign", "store-idc",
            "tiktok_webapp_theme", "tiktok_webapp_theme_source", "tt-target-idc",
            "tt-target-idc-sign", "tt_session_tlb_tag",
            "passport-sotl-auth-token-nonce_test-a",
            "passport-sotl-auth-token-nonce_test-b",
        )
        header = "Cookie: " + "; ".join(
            f"{name}=synthetic-value-{index}" for index, name in enumerate(names)
        )
        parsed = parse_auth_input(header)
        self.assertEqual(set(parsed["cookies"]), set(names))
        self.assertEqual(parsed["count"], len(names))

    def test_manager_attaches_cookie_export_nonce_and_site_cookies(self):
        fake_http = FakeHttpSession()
        parsed = parse_auth_input(
            "Cookie: sessionid=synthetic-session-value; store-idc=synthetic-region; "
            "passport-sotl-auth-token-nonce_test=synthetic-nonce"
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager(parsed["cookies"])
        self.assertIn("sessionid", fake_http.cookies.values)
        self.assertIn("store-idc", fake_http.cookies.values)
        self.assertIn("passport-sotl-auth-token-nonce_test", fake_http.cookies.values)
        manager.close()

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

    def test_account_verification_returns_email_phone_and_sec_uid_only_when_tiktok_provides_them(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "message": "success",
                    "data": {
                        "user_id_str": "12345",
                        "username": "sample_user",
                        "screen_name": "Sample",
                        "secUid": "synthetic-sec-id",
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
        self.assertEqual(info["sec_uid"], "synthetic-sec-id")
        self.assertEqual(info["email"], "private@example.invalid")
        self.assertEqual(info["phone"], "+10000000000")

    def test_account_verification_does_not_invent_missing_email_or_phone(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "message": "success",
                    "data": {
                        "user_id_str": "12345",
                        "username": "sample_user",
                        "screen_name": "Sample",
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            info = TikTokManager({"sessionid": "session-value-123456"}).get_account_info()
        self.assertTrue(info["valid"])
        self.assertNotIn("email", info)
        self.assertNotIn("phone", info)

    def test_nested_account_identity_and_sec_uid_are_supported(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "status_code": 0,
                    "data": {
                        "user": {
                            "user_id_str": "12345",
                            "username": "nested_user",
                            "nickname": "Nested name",
                            "secUid": "MS4wLjABAAAA-nested",
                        }
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            info = TikTokManager({"sessionid": "session-value-123456"}).get_account_info()
        self.assertTrue(info["valid"])
        self.assertEqual(info["uid"], "12345")
        self.assertEqual(info["username"], "nested_user")
        self.assertEqual(info["name"], "Nested name")
        self.assertEqual(info["sec_uid"], "MS4wLjABAAAA-nested")

    def test_account_verification_accepts_camel_case_status_code(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "statusCode": 0,
                    "data": {
                        "user": {
                            "user_id_str": "12345",
                            "uniqueId": "camel_case_user",
                        }
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            info = TikTokManager({"sessionid": "session-value-123456"}).get_account_info()
        self.assertTrue(info["valid"])
        self.assertEqual(info["uid"], "12345")
        self.assertEqual(info["username"], "camel_case_user")

    def test_account_display_fields_reject_controls_and_overlong_values(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "message": "success",
                    "data": {
                        "user_id_str": "12345",
                        "username": "safe_user",
                        "screen_name": "Unsafe\n" + ("x" * 300),
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            info = TikTokManager({"sessionid": "session-value-123456"}).get_account_info()
        self.assertEqual(info["username"], "safe_user")
        self.assertEqual(info["name"], "safe_user")
        self.assertNotIn("\n", info["name"])

    def test_optional_profile_stats_are_read_only_and_tiktok_sourced(self):
        profile_json = (
            '{"__DEFAULT_SCOPE__":{"webapp.user-detail":{"userInfo":'
            '{"user":{"secUid":"MS4wLjABAAAA-profile","nickname":"Profile name",'
            '"signature":"Public bio","verified":true},'
            '"stats":{"followerCount":123,"followingCount":45,'
            '"heartCount":678,"videoCount":9}}}}}'
        )
        profile_html = (
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + profile_json
            + "</script>"
        )
        fake_http = FakeHttpSession()
        fake_http.get = MagicMock(
            side_effect=[
                FakeResponse(
                    {
                        "message": "success",
                        "data": {
                            "user_id_str": "12345",
                            "username": "sample_user",
                            "screen_name": "Sample",
                        },
                    }
                ),
                FakeResponse({}, text=profile_html),
            ]
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            info = TikTokManager({"sessionid": "session-value-123456"}).get_account_info()
        self.assertEqual(info["sec_uid"], "MS4wLjABAAAA-profile")
        self.assertEqual(info["bio"], "Public bio")
        self.assertEqual(info["followers"], "123")
        self.assertEqual(info["following"], "45")
        self.assertEqual(info["likes"], "678")
        self.assertEqual(info["videos"], "9")
        self.assertIs(info["verified"], True)

    def test_sec_uid_is_never_replaced_by_numeric_account_id(self):
        fake_http = FakeHttpSession(FakeResponse({}, status_code=404))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            self.assertEqual(manager.get_sec_uid("12345", ""), "")
            self.assertEqual(manager.get_sec_uid("12345", "sample_user"), "")

    def test_sec_uid_is_read_from_tiktok_profile_json(self):
        payload = (
            '{"__DEFAULT_SCOPE__":{"webapp.user-detail":{"userInfo":'
            '{"user":{"secUid":"MS4wLjABAAAA-synthetic"}}}}}'
        )
        html = (
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + payload
            + "</script>"
        )
        fake_http = FakeHttpSession(FakeResponse({}, text=html))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            self.assertEqual(
                manager.get_sec_uid("12345", "sample_user"),
                "MS4wLjABAAAA-synthetic",
            )

    def test_repost_list_parses_nested_aweme_list_and_safe_thumbnail(self):
        video_id = "1234567890123456789"
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "status_code": 0,
                    "data": {
                        "aweme_list": [
                            {
                                "aweme_id": video_id,
                                "desc": "Synthetic repost",
                                "video": {
                                    "cover": {
                                        "url_list": [
                                            "https://p16-sign.tiktokcdn-us.com/tos/cover.jpg"
                                        ]
                                    }
                                },
                            }
                        ],
                        "cursor": 30,
                        "has_more": 1,
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            result = manager.fetch_videos(
                "12345", "reposts", count=30, cursor=0, sec_uid="MS4wLjABAAAA-synthetic"
            )
        self.assertEqual(result["ids"], [video_id])
        self.assertEqual(result["videos"][0]["description"], "Synthetic repost")
        self.assertEqual(
            result["videos"][0]["cover_url"],
            "https://p16-sign.tiktokcdn-us.com/tos/cover.jpg",
        )
        self.assertEqual(result["cursor"], 30)
        self.assertTrue(result["has_more"])
        request_params = fake_http.get_calls[0][1]["params"]
        self.assertEqual(request_params["secUid"], "MS4wLjABAAAA-synthetic")

    def test_repost_list_accepts_other_documented_container_shapes_and_empty_lists(self):
        for key in ("itemList", "item_list", "items"):
            with self.subTest(key=key):
                fake_http = FakeHttpSession(
                    FakeResponse(
                        {"status_code": 0, "data": {key: [{"id": "1234567890123456789"}]}}
                    )
                )
                with patch("private_actions.requests.Session", return_value=fake_http):
                    result = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                        "12345", "reposts", sec_uid="MS4wLjABAAAA-synthetic"
                    )
                self.assertEqual(result["ids"], ["1234567890123456789"])

        fake_http = FakeHttpSession(FakeResponse({"status_code": 0, "data": {"aweme_list": []}}))
        with patch("private_actions.requests.Session", return_value=fake_http):
            empty = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                "12345", "reposts", sec_uid="MS4wLjABAAAA-synthetic"
            )
        self.assertEqual(empty["ids"], [])
        self.assertEqual(empty["error"], "")

    def test_repost_list_accepts_top_level_and_bare_data_list_shapes(self):
        video_id = "1234567890123456789"
        fixtures = (
            {"status_code": 0, "aweme_list": [{"awemeId": video_id}]},
            {"status_code": 0, "items": [{"aweme_id": video_id}]},
            {"status_code": 0, "data": [{"id": video_id}]},
        )
        for payload in fixtures:
            with self.subTest(payload=payload):
                fake_http = FakeHttpSession(FakeResponse(payload))
                with patch("private_actions.requests.Session", return_value=fake_http):
                    result = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                        "12345", "reposts", sec_uid="MS4wLjABAAAA-synthetic"
                    )
                self.assertEqual(result["ids"], [video_id])

    def test_repost_list_ignores_invalid_and_duplicate_video_entries(self):
        first = "1234567890123456789"
        second = "9876543210987654321"
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "status_code": 0,
                    "data": {
                        "itemList": [
                            None,
                            {"id": "not-a-video-id"},
                            {"awemeId": first},
                            {"aweme_id": first},
                            {"id": second},
                        ]
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            result = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                "12345", "reposts", sec_uid="MS4wLjABAAAA-synthetic"
            )
        self.assertEqual(result["ids"], [first, second])

    def test_invalid_list_count_or_cursor_fails_without_network_request(self):
        fake_http = FakeHttpSession(FakeResponse({"status_code": 0, "data": {"items": []}}))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "session-value-123456"})
            for kwargs in ({"count": "bad"}, {"cursor": None}, {"count": True}):
                with self.subTest(kwargs=kwargs):
                    result = manager.fetch_videos("12345", "reposts", **kwargs)
                    self.assertEqual(result["error"], "invalid_request")
        self.assertEqual(fake_http.get_calls, [])

    def test_repost_list_reports_safe_api_error_and_omits_invalid_sec_uid(self):
        fake_http = FakeHttpSession(
            FakeResponse({"status_code": 10221, "status_msg": "private account"})
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            result = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                "12345", "reposts", sec_uid="12345"
            )
        self.assertEqual(result["ids"], [])
        self.assertEqual(result["error"], "api_code_10221")
        params = fake_http.get_calls[0][1]["params"]
        self.assertNotIn("secUid", params)
        self.assertEqual(params["user_id"], "12345")

    def test_success_json_without_list_is_list_unavailable_and_logs_shape_only(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "status_code": 0,
                    "status_msg": "private-message-must-not-be-logged",
                    "cursor": 0,
                    "hasMore": False,
                    "private_account_id": "private-id-must-not-be-logged",
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            with self.assertLogs("private_actions", level="INFO") as captured:
                result = manager.fetch_videos(
                    "private-user-id", "reposts", sec_uid="synthetic-sec-uid"
                )

        self.assertEqual(result["error"], "list_unavailable")
        output = "\n".join(captured.output)
        self.assertIn("api_code=0", output)
        self.assertIn("list_count=none", output)
        self.assertIn("json_root_type=dict", output)
        self.assertNotIn("private-message-must-not-be-logged", output)
        self.assertNotIn("private-id-must-not-be-logged", output)
        self.assertNotIn("private-user-id", output)
        self.assertNotIn("synthetic-sec-uid", output)

    def test_empty_json_object_is_not_misreported_as_request_failed(self):
        fake_http = FakeHttpSession(FakeResponse({}))
        with patch("private_actions.requests.Session", return_value=fake_http):
            result = TikTokManager({"sessionid": "synthetic-session-value"}).fetch_videos(
                "12345", "reposts"
            )
        self.assertEqual(result["error"], "list_unavailable")

    def test_non_json_200_response_is_invalid_response_without_body_logging(self):
        response = FakeResponse(None, status_code=200, text="cookie=private-sentinel")
        response.json = MagicMock(side_effect=ValueError("private-body-sentinel"))
        fake_http = FakeHttpSession(response)
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            with self.assertLogs("private_actions", level="WARNING") as captured:
                result = manager.fetch_videos("12345", "reposts")

        self.assertEqual(result["error"], "invalid_response")
        output = "\n".join(captured.output)
        self.assertIn("json_decode_exception_type=ValueError", output)
        self.assertNotIn("private-sentinel", output)
        self.assertNotIn("private-body-sentinel", output)

    def test_non_object_json_roots_log_only_safe_root_type(self):
        cases = (
            ([{"id": "private-video-id"}], "list"),
            ("private-body-sentinel", "other"),
            (None, "other"),
        )
        for payload, expected_root_type in cases:
            with self.subTest(root_type=expected_root_type):
                fake_http = FakeHttpSession(FakeResponse(payload))
                with patch("private_actions.requests.Session", return_value=fake_http):
                    manager = TikTokManager({"sessionid": "synthetic-session-value"})
                    with self.assertLogs("private_actions", level="INFO") as captured:
                        result = manager.fetch_videos("12345", "reposts")

                self.assertEqual(result["error"], "invalid_response")
                output = "\n".join(captured.output)
                self.assertIn(f"json_root_type={expected_root_type}", output)
                self.assertNotIn("private-video-id", output)
                self.assertNotIn("private-body-sentinel", output)

    def test_http_error_is_classified_without_response_body_logging(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {"private": "private-body-sentinel"},
                status_code=429,
                text="private-body-sentinel",
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            with self.assertLogs("private_actions", level="WARNING") as captured:
                result = manager.fetch_videos("12345", "reposts")

        self.assertEqual(result["error"], "http_429")
        output = "\n".join(captured.output)
        self.assertIn("http=429", output)
        self.assertNotIn("private-body-sentinel", output)

    def test_timeout_and_connection_errors_log_only_safe_exception_class(self):
        for error, expected in (
            (requests.Timeout("private-cookie-sentinel"), "timeout"),
            (requests.ConnectionError("private-cookie-sentinel"), "network_error"),
        ):
            with self.subTest(expected=expected):
                fake_http = FakeHttpSession()
                fake_http.get = MagicMock(side_effect=error)
                with patch("private_actions.requests.Session", return_value=fake_http):
                    manager = TikTokManager({"sessionid": "synthetic-session-value"})
                    with self.assertLogs("private_actions", level="WARNING") as captured:
                        result = manager.fetch_videos("12345", "reposts")
                self.assertEqual(result["error"], expected)
                output = "\n".join(captured.output)
                self.assertIn("exception_type=ConnectionError", output) if expected == "network_error" else self.assertIn("reason=timeout", output)
                self.assertNotIn("private-cookie-sentinel", output)

    def test_unexpected_request_exception_logs_class_not_message(self):
        fake_http = FakeHttpSession()
        fake_http.get = MagicMock(side_effect=RuntimeError("private-secuid-sentinel"))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            with self.assertLogs("private_actions", level="WARNING") as captured:
                result = manager.fetch_videos("12345", "reposts")

        self.assertEqual(result["error"], "request_failed")
        output = "\n".join(captured.output)
        self.assertIn("exception_type=RuntimeError", output)
        self.assertNotIn("private-secuid-sentinel", output)

    def test_untrusted_thumbnail_urls_are_discarded(self):
        for url in (
            "https://example.invalid/cover.jpg",
            "http://p16-sign.tiktokcdn-us.com/cover.jpg",
            "https://user@p16-sign.tiktokcdn-us.com/cover.jpg",
            "https://p16-sign.tiktokcdn-us.com:444/cover.jpg",
            "https://evil-tiktokcdn.com/cover.jpg",
        ):
            with self.subTest(url=url):
                fake_http = FakeHttpSession(
                    FakeResponse(
                        {
                            "status_code": 0,
                            "data": {
                                "itemList": [
                                    {
                                        "id": "1234567890123456789",
                                        "video": {"cover": {"url_list": [url]}},
                                    }
                                ]
                            },
                        }
                    )
                )
                with patch("private_actions.requests.Session", return_value=fake_http):
                    result = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                        "12345", "reposts", sec_uid="MS4wLjABAAAA-synthetic"
                    )
                self.assertEqual(result["videos"][0]["cover_url"], "")

    def test_thumbnail_parser_uses_first_safe_url_from_fallback_candidates(self):
        video_id = "1234567890123456789"
        safe_url = "https://p16-sign.tiktokcdn-us.com/cover.jpg?token=synthetic"
        fake_http = FakeHttpSession(
            FakeResponse(
                {
                    "status_code": 0,
                    "data": {
                        "itemList": [
                            {
                                "id": video_id,
                                "video": {
                                    "cover": {
                                        "url_list": [
                                            "https://example.invalid/unsafe.jpg",
                                            safe_url,
                                        ]
                                    }
                                },
                            }
                        ]
                    },
                }
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            result = TikTokManager({"sessionid": "session-value-123456"}).fetch_videos(
                "12345", "reposts", sec_uid="MS4wLjABAAAA-synthetic"
            )
        self.assertEqual(result["videos"][0]["cover_url"], safe_url)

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
        self.assertIn("/tiktok/v1/upvote/delete", fake_http.post_calls[0][0])

    def test_repost_delete_uses_verified_single_item_request_without_action_type(self):
        fake_http = FakeHttpSession(
            FakeResponse(
                {"status_code": 0, "status_msg": "", "delete_result": 1, "extra": {}}
            )
        )
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            success, reason = manager.remove_video("1234567890123456789", "reposts")

        self.assertTrue(success)
        self.assertEqual(reason, "")
        self.assertEqual(len(fake_http.post_calls), 1)
        url, kwargs = fake_http.post_calls[0]
        self.assertTrue(url.endswith("/tiktok/v1/upvote/delete"))
        self.assertEqual(kwargs["params"], {"aid": "1988", "item_id": "1234567890123456789"})
        self.assertEqual(kwargs["data"], "")
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/x-www-form-urlencoded")

    def test_repost_delete_empty_response_is_not_reported_as_success(self):
        fake_http = FakeHttpSession(FakeResponse({}))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            success, reason = manager.remove_video("1234567890123456789", "reposts")

        self.assertFalse(success)
        self.assertEqual(reason, "invalid_response")

    def test_non_success_http_status_is_reported_without_body(self):
        fake_http = FakeHttpSession(FakeResponse({}, status_code=403))
        with patch("private_actions.requests.Session", return_value=fake_http):
            manager = TikTokManager({"sessionid": "synthetic-session-value"})
            success, reason = manager.remove_video("1234567890123456789", "reposts")
        self.assertFalse(success)
        self.assertEqual(reason, "http_403")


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

    def install_repost_session(self, count=3, has_more=False):
        video_ids = [f"{index + 1}234567890123456789" for index in range(count)]
        manager = MagicMock()
        manager.get_sec_uid.return_value = "MS4wLjABAAAA-synthetic"
        manager.fetch_videos.return_value = {
            "ids": video_ids,
            "videos": [
                {
                    "id": video_id,
                    "description": f"Synthetic repost {index + 1}",
                    "cover_url": "https://p16-sign.tiktokcdn-us.com/cover.jpg",
                }
                for index, video_id in enumerate(video_ids)
            ],
            "cursor": 30,
            "has_more": has_more,
            "error": "",
        }
        manager.remove_video.return_value = (True, "")
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"uid": "12345", "username": "sample_user"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }
        return manager, video_ids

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

    def test_old_private_callback_is_gated_after_section_is_merged_with_vip(self):
        self.section.vip_access = lambda _user_id: False
        self.section.vip_trial_available = lambda _user_id: True

        self.run_async(self.section.callback(self.call("private:consent")))

        self.assertNotIn(self.user.id, self.section.pending_sessions)
        self.fake_bot.answer_callback_query.assert_awaited_once()
        self.assertIn("VIP", self.fake_bot.send_message.await_args.kwargs["text"])
        markup = self.fake_bot.send_message.await_args.kwargs["reply_markup"]
        self.assertTrue(any(
            button.callback_data == "vip:trial"
            for row in markup.keyboard for button in row
        ))

    def test_pending_session_text_is_not_processed_after_vip_merge(self):
        self.section.vip_access = lambda _user_id: False
        self.section.vip_trial_available = lambda _user_id: True
        self.section.pending_sessions[self.user.id] = self.section._now() + 60

        handled = self.run_async(
            self.section.handle_message(self.private_message, "private-session-input")
        )

        self.assertTrue(handled)
        self.assertIn(self.user.id, self.section.pending_sessions)
        self.fake_bot.delete_message.assert_awaited_once_with(321, 654)
        self.assertIn("حُذفت رسالتها", self.fake_bot.send_message.await_args.kwargs["text"])

    def test_cancel_remains_available_when_vip_access_is_required(self):
        self.section.vip_access = lambda _user_id: False
        self.section.pending_sessions[self.user.id] = self.section._now() + 60

        handled = self.run_async(self.section.handle_message(self.private_message, "/cancel"))

        self.assertTrue(handled)
        self.assertNotIn(self.user.id, self.section.pending_sessions)
        self.fake_bot.reply_to.assert_awaited_once()
        self.fake_bot.send_message.assert_not_awaited()

    def test_pending_private_input_in_group_does_not_show_vip_prompt(self):
        self.section.vip_access = lambda _user_id: False
        self.section.pending_sessions[self.user.id] = self.section._now() + 60
        group_message = SimpleNamespace(
            chat=SimpleNamespace(id=-100321, type="group"),
            from_user=self.user,
            message_id=654,
        )

        handled = self.run_async(self.section.handle_message(group_message, "secret"))

        self.assertTrue(handled)
        self.fake_bot.reply_to.assert_awaited_once()
        self.fake_bot.send_message.assert_not_awaited()

    def test_pending_session_file_is_not_downloaded_after_vip_merge(self):
        self.section.vip_access = lambda _user_id: False
        self.section.vip_trial_available = lambda _user_id: False
        self.section.pending_sessions[self.user.id] = self.section._now() + 60
        message = SimpleNamespace(
            chat=self.private_message.chat,
            from_user=self.user,
            message_id=654,
            document=SimpleNamespace(
                file_name="cookies.json",
                mime_type="application/json",
                file_size=100,
                file_id="synthetic-file-id",
            ),
        )

        handled = self.run_async(self.section.handle_document(message))

        self.assertTrue(handled)
        self.fake_bot.delete_message.assert_awaited_once_with(321, 654)
        self.fake_bot.send_message.assert_awaited_once()
        self.assertEqual(
            self.fake_bot.send_message.await_args.kwargs["text"],
            "لم تتم معالجة بيانات الجلسة، وحُذفت رسالتها لأن هذا الإجراء يتطلب عضوية VIP فعالة.",
        )

    def test_linked_account_does_not_offer_private_actions_after_vip_merge(self):
        self.section.vip_access = lambda _user_id: False
        self.install_repost_session()
        self.private_message.text = "https://www.tiktok.com/@sample/video/1234567890123456789"

        offered = self.run_async(
            self.section.offer_video_actions(self.private_message, self.private_message.text)
        )

        self.assertFalse(offered)
        self.fake_bot.send_message.assert_not_awaited()

    def test_session_message_is_deleted_and_account_card_shows_only_returned_fields(self):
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
        self.assertIn("must-not-show@example.invalid", result_text)
        self.assertIn("must-not-show", result_text)
        self.assertIn("البريد", result_text)
        self.assertIn("الرقم", result_text)
        fake_manager.close.assert_not_called()
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_account_card_is_private_and_missing_contact_fields_are_not_fabricated(self):
        manager = MagicMock()
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"name": "Sample", "username": "sample_user", "uid": "12345"},
            "expires_at": self.section._now() + SESSION_IDLE_TTL_SECONDS,
        }

        async def run_flow():
            await self.section.send_menu(-100321, self.user, language="ar")
            group_text = self.fake_bot.send_message.await_args.kwargs["text"]
            self.fake_bot.send_message.reset_mock()
            await self.section.send_menu(321, self.user, language="ar")
            private_menu_text = self.fake_bot.send_message.await_args.kwargs["text"]
            self.fake_bot.send_message.reset_mock()
            call = SimpleNamespace(
                id="accounts",
                data="private:accounts",
                from_user=self.user,
                message=SimpleNamespace(
                    message_id=800,
                    chat=SimpleNamespace(id=321, type="private"),
                ),
            )
            await self.section.callback(call)
            account_text = self.fake_bot.send_message.await_args.kwargs["text"]
            self.section._cancel_expiry(self.user.id)
            return group_text, private_menu_text, account_text

        group_text, private_menu_text, account_text = self.run_async(run_flow())
        self.assertNotIn("12345", group_text)
        self.assertNotIn("@sample_user", group_text)
        self.assertIn("الحساب خاصة", group_text)
        self.assertTrue(private_menu_text.startswith("مرحباً بك في القسم الخاص"))
        self.assertNotIn("@sample_user", private_menu_text)
        self.assertIn("البريد: لم يقدمه رد TikTok", account_text)
        self.assertIn("الرقم: لم يقدمه رد TikTok", account_text)
        manager.close.assert_not_called()

    def test_private_menu_uses_standard_message_and_keeps_action_buttons(self):
        self.run_async(self.section.send_menu(321, self.user, language="ar"))

        self.sent_rich.assert_not_awaited()
        self.fake_bot.send_message.assert_awaited_once()
        sent = self.fake_bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 321)
        self.assertIn("مرحباً بك في القسم الخاص", sent["text"])
        callback_data = {
            button.callback_data
            for row in sent["reply_markup"].keyboard
            for button in row
        }
        self.assertIn("private:reposts", callback_data)
        self.assertIn("private:following", callback_data)
        self.assertIn("private:accounts", callback_data)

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

    def test_repost_gallery_is_numbered_paged_and_loads_thumbnail_photos(self):
        manager, video_ids = self.install_repost_session(count=6)

        async def run_flow():
            await self.section.callback(self.call("private:reposts"))
            token = next(iter(self.section.repost_catalogs))
            await self.section.callback(self.call(f"private:repost:page:{token}:1"))
            return token

        token = self.run_async(run_flow())
        self.assertEqual(manager.fetch_videos.call_count, 1)
        self.assertEqual(self.fake_bot.send_photo.await_count, 6)
        self.assertGreaterEqual(self.fake_bot.delete_message.await_count, 5)
        text = self.fake_bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("6.", text)
        self.assertIn(video_ids[5], text)
        callbacks = {
            button.callback_data
            for row in self.fake_bot.edit_message_text.await_args.kwargs["reply_markup"].keyboard
            for button in row
        }
        self.assertIn(f"private:repost:select:{token}", callbacks)
        self.assertIn(f"private:repost:count:{token}", callbacks)
        self.assertIn(f"private:repost:all:{token}", callbacks)
        manager.remove_video.assert_not_called()
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_selected_repost_ids_are_locked_to_confirmation_and_delete_only_after_confirm(self):
        manager, video_ids = self.install_repost_session(count=3)

        async def run_selection():
            await self.section.callback(self.call("private:reposts"))
            catalog_token = next(iter(self.section.repost_catalogs))
            await self.section.callback(self.call(f"private:repost:select:{catalog_token}"))
            await self.section.handle_message(self.private_message, "2")
            confirmation_token, action = next(iter(self.section.confirmations.items()))
            return confirmation_token, action

        confirm_token, action = self.run_async(run_selection())
        self.assertEqual(action["direct_ids"], [video_ids[1]])
        self.assertEqual(action["selected_numbers"], [2])
        self.assertIn(video_ids[1], self.fake_bot.send_message.await_args.kwargs["text"])
        manager.remove_video.assert_not_called()

        async def confirm():
            await self.section.callback(self.call(f"private:confirm:{confirm_token}"))
            await self.section.active_tasks[self.user.id]

        self.run_async(confirm())
        manager.remove_video.assert_called_once_with(video_ids[1], "reposts")
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_repost_count_selects_first_n_ids_and_all_selects_every_listed_id(self):
        manager, video_ids = self.install_repost_session(count=4)

        async def count_flow():
            await self.section.callback(self.call("private:reposts"))
            catalog_token = next(iter(self.section.repost_catalogs))
            await self.section.callback(self.call(f"private:repost:count:{catalog_token}"))
            await self.section.handle_message(self.private_message, "2")
            return next(iter(self.section.confirmations.values()))

        count_action = self.run_async(count_flow())
        self.assertEqual(count_action["direct_ids"], video_ids[:2])
        self.assertEqual(count_action["selected_numbers"], [1, 2])
        manager.remove_video.assert_not_called()

        self.section.confirmations.clear()
        self.section.repost_catalogs.clear()
        self.fake_bot.edit_message_text.reset_mock()
        manager.fetch_videos.reset_mock()

        async def all_flow():
            await self.section.callback(self.call("private:reposts"))
            catalog_token = next(iter(self.section.repost_catalogs))
            await self.section.callback(self.call(f"private:repost:all:{catalog_token}"))
            return next(iter(self.section.confirmations.values()))

        all_action = self.run_async(all_flow())
        self.assertEqual(all_action["direct_ids"], video_ids)
        self.assertEqual(all_action["selected_numbers"], [1, 2, 3, 4])
        manager.remove_video.assert_not_called()
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_unusable_repost_list_reports_read_only_failure_without_deletion(self):
        manager, _video_ids = self.install_repost_session(count=1)
        manager.fetch_videos.return_value = {
            "ids": [], "videos": [], "cursor": 0, "has_more": False,
            "error": "api_code_10221",
        }
        self.run_async(self.section.callback(self.call("private:reposts")))
        text = self.fake_bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("لم يبدأ أي حذف", text)
        self.assertIn("api_code_10221", text)
        manager.remove_video.assert_not_called()
        self.section.user_sessions[self.user.id]["manager"].close()

    def test_catalog_fetches_multiple_pages_deduplicates_ids_and_preserves_order(self):
        first = [str(1_000_000_000_000_000_000 + index) for index in range(30)]
        second = [first[-1]] + [
            str(1_000_000_000_000_000_000 + index) for index in range(30, 59)
        ]
        manager = MagicMock()
        manager.get_sec_uid.return_value = "MS4wLjABAAAA-synthetic"
        manager.fetch_videos.side_effect = [
            {
                "videos": [{"id": video_id, "description": "first"} for video_id in first],
                "cursor": 30,
                "has_more": True,
                "error": "",
            },
            {
                "videos": [{"id": video_id, "description": "second"} for video_id in second],
                "cursor": 60,
                "has_more": False,
                "error": "",
            },
        ]

        result = PrivateSection._fetch_repost_catalog(
            manager, {"uid": "12345", "username": "sample_user"}
        )

        self.assertEqual(len(result["videos"]), 59)
        self.assertEqual(result["videos"][0]["id"], first[0])
        self.assertEqual(result["videos"][-1]["id"], second[-1])
        self.assertFalse(result["truncated"])
        self.assertEqual(
            [call.kwargs["cursor"] for call in manager.fetch_videos.call_args_list],
            [0, 30],
        )

    def test_catalog_caps_at_500_and_flags_more_items_as_truncated(self):
        manager = MagicMock()
        manager.get_sec_uid.return_value = "MS4wLjABAAAA-synthetic"

        def page(_uid, _mode, count, cursor, sec_uid):
            self.assertEqual(count, 30)
            self.assertEqual(sec_uid, "MS4wLjABAAAA-synthetic")
            videos = [
                {"id": str(1_000_000_000_000_000_000 + cursor + offset)}
                for offset in range(30)
            ]
            return {
                "videos": videos,
                "cursor": cursor + 30,
                "has_more": True,
                "error": "",
            }

        manager.fetch_videos.side_effect = page
        result = PrivateSection._fetch_repost_catalog(
            manager, {"uid": "12345", "username": "sample_user"}
        )

        self.assertEqual(MAX_REPOST_CATALOG_ITEMS, 500)
        self.assertEqual(MAX_REPOST_CATALOG_PAGES, 17)
        self.assertEqual(len(result["videos"]), 500)
        self.assertTrue(result["truncated"])
        self.assertEqual(manager.fetch_videos.call_count, 17)

    def test_catalog_marks_mid_page_error_and_non_advancing_cursor_as_truncated(self):
        manager = MagicMock()
        manager.get_sec_uid.return_value = "MS4wLjABAAAA-synthetic"
        manager.fetch_videos.side_effect = [
            {
                "videos": [{"id": "1234567890123456789"}],
                "cursor": 30,
                "has_more": True,
                "error": "",
            },
            {"videos": [], "cursor": 30, "has_more": False, "error": "api_code_10221"},
        ]
        result = PrivateSection._fetch_repost_catalog(manager, {"uid": "12345"})
        self.assertEqual([item["id"] for item in result["videos"]], ["1234567890123456789"])
        self.assertTrue(result["truncated"])

        manager.fetch_videos.reset_mock()
        manager.fetch_videos.side_effect = None
        manager.fetch_videos.return_value = {
            "videos": [{"id": "1234567890123456789"}],
            "cursor": 0,
            "has_more": True,
            "error": "",
        }
        stuck = PrivateSection._fetch_repost_catalog(manager, {"uid": "12345"})
        self.assertEqual(len(stuck["videos"]), 1)
        self.assertTrue(stuck["truncated"])
        self.assertEqual(manager.fetch_videos.call_count, 1)

    def test_select_all_on_capped_catalog_means_all_500_shown_ids(self):
        manager, video_ids = self.install_repost_session(count=MAX_REPOST_CATALOG_ITEMS)
        manager.fetch_videos.return_value["has_more"] = True

        async def run_flow():
            await self.section.callback(self.call("private:reposts"))
            token = next(iter(self.section.repost_catalogs))
            markup = self.fake_bot.edit_message_text.await_args.kwargs["reply_markup"]
            labels = [button.text for row in markup.keyboard for button in row]
            self.assertIn("اختيار كل المعروض", labels)
            await self.section.callback(self.call(f"private:repost:all:{token}"))
            return next(iter(self.section.confirmations.values()))

        action = self.run_async(run_flow())
        self.assertEqual(len(action["direct_ids"]), MAX_REPOST_CATALOG_ITEMS)
        self.assertEqual(action["direct_ids"], video_ids)
        self.assertTrue(action["catalog_truncated"])
        manager.remove_video.assert_not_called()
        manager.close()

    def test_gallery_callbacks_reject_expired_or_foreign_catalogs(self):
        manager, video_ids = self.install_repost_session(count=1)
        self.section.repost_catalogs["expired-list"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "manager": manager,
            "videos": [{"id": video_ids[0]}],
            "expires_at": 0,
        }

        async def run_flow():
            await self.section.callback(self.call("private:repost:select:expired-list"))
            self.section.repost_catalogs["owned-list"] = {
                "user_id": self.user.id,
                "chat_id": 321,
                "manager": manager,
                "videos": [{"id": video_ids[0]}],
                "expires_at": self.section._now() + 60,
            }
            foreign_user = SimpleNamespace(id=999, language_code="ar")
            foreign = SimpleNamespace(
                id="foreign-user-callback",
                data="private:repost:select:owned-list",
                from_user=foreign_user,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=321, type="private"), message_id=777
                ),
            )
            await self.section.callback(foreign)
            wrong_chat = SimpleNamespace(
                id="wrong-chat-callback",
                data="private:repost:select:owned-list",
                from_user=self.user,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=322, type="private"), message_id=778
                ),
            )
            await self.section.callback(wrong_chat)

        self.run_async(run_flow())
        self.assertNotIn(self.user.id, self.section.pending_selections)
        self.assertNotIn("expired-list", self.section.repost_catalogs)
        self.assertEqual(self.fake_bot.answer_callback_query.await_count, 3)
        self.assertTrue(all(call.kwargs.get("show_alert") for call in self.fake_bot.answer_callback_query.await_args_list))
        manager.remove_video.assert_not_called()
        manager.close()

    def test_confirmation_expiry_and_wrong_owner_do_not_start_or_consume_it(self):
        manager = MagicMock()
        replacement_manager = MagicMock()
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {"uid": "12345"},
            "expires_at": self.section._now() + 60,
        }
        self.section.confirmations["expired-confirm"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "mode": "reposts",
            "count": 1,
            "direct_ids": ["1234567890123456789"],
            "manager": manager,
            "expires_at": 0,
        }
        self.section.confirmations["foreign-confirm"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "mode": "reposts",
            "count": 1,
            "direct_ids": ["1234567890123456789"],
            "manager": manager,
            "expires_at": self.section._now() + 60,
        }
        self.section.confirmations["changed-session-confirm"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "mode": "reposts",
            "count": 1,
            "direct_ids": ["1234567890123456789"],
            "manager": manager,
            "expires_at": self.section._now() + 60,
        }

        async def run_flow():
            await self.section.callback(self.call("private:confirm:expired-confirm"))
            foreign_user = SimpleNamespace(id=999, language_code="ar")
            foreign = SimpleNamespace(
                id="foreign-confirm-callback",
                data="private:confirm:foreign-confirm",
                from_user=foreign_user,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=321, type="private"), message_id=777
                ),
            )
            await self.section.callback(foreign)
            self.section.user_sessions[self.user.id]["manager"] = replacement_manager
            await self.section.callback(self.call("private:confirm:changed-session-confirm"))

        self.run_async(run_flow())
        self.assertIn("expired-confirm", self.section.confirmations)
        self.assertIn("foreign-confirm", self.section.confirmations)
        self.assertIn("changed-session-confirm", self.section.confirmations)
        self.assertEqual(self.section.active_tasks, {})
        manager.remove_video.assert_not_called()
        manager.close()
        replacement_manager.close()

    def test_confirmation_token_is_not_consumed_if_an_operation_is_already_active(self):
        manager = MagicMock()
        self.section.user_sessions[self.user.id] = {
            "manager": manager,
            "info": {},
            "expires_at": self.section._now() + 60,
        }
        self.section.confirmations["still-available"] = {
            "user_id": self.user.id,
            "chat_id": 321,
            "mode": "likes",
            "count": 1,
            "expires_at": self.section._now() + 60,
        }
        self.section.active_tasks[self.user.id] = object()

        self.run_async(self.section.callback(self.call("private:confirm:still-available")))

        self.assertIn("still-available", self.section.confirmations)
        manager.remove_video.assert_not_called()
        self.section.active_tasks.clear()
        manager.close()

    def test_session_logout_during_catalog_fetch_prevents_catalog_storage(self):
        manager, _video_ids = self.install_repost_session(count=1)
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def pause_fetch(*_args):
            waiting.set()
            await release.wait()
            return {
                "videos": [{"id": "1234567890123456789", "description": "synthetic"}],
                "error": "",
                "truncated": False,
            }

        async def run_flow():
            with patch("private_section.asyncio.to_thread", side_effect=pause_fetch):
                loading = asyncio.create_task(
                    self.section._begin_repost_catalog(self.user.id, 321, False)
                )
                await waiting.wait()
                await self.section.callback(self.call("private:logout"))
                release.set()
                await loading

        self.run_async(run_flow())
        self.assertNotIn(self.user.id, self.section.user_sessions)
        self.assertEqual(self.section.repost_catalogs, {})
        self.assertNotIn(self.user.id, self.section.repost_loads)
        self.assertIn("تغيّرت الجلسة", self.fake_bot.edit_message_text.await_args.kwargs["text"])
        manager.close.assert_called_once()

    def test_concurrent_repost_list_requests_do_not_start_duplicate_fetches(self):
        manager, _video_ids = self.install_repost_session(count=1)
        waiting = asyncio.Event()
        release = asyncio.Event()
        fetch_calls = []

        async def pause_fetch(*_args):
            fetch_calls.append(1)
            waiting.set()
            await release.wait()
            return {
                "videos": [{"id": "1234567890123456789", "description": "synthetic"}],
                "error": "",
                "truncated": False,
            }

        async def run_flow():
            with patch("private_section.asyncio.to_thread", side_effect=pause_fetch):
                loading = asyncio.create_task(
                    self.section._begin_repost_catalog(self.user.id, 321, False)
                )
                await waiting.wait()
                await self.section.callback(self.call("private:reposts"))
                release.set()
                await loading

        self.run_async(run_flow())
        self.assertEqual(fetch_calls, [1])
        self.assertEqual(len(self.section.repost_catalogs), 1)
        self.assertNotIn(self.user.id, self.section.repost_loads)
        self.assertIn("قيد التحميل", self.fake_bot.send_message.await_args.kwargs["text"])
        manager.close()

    def test_gallery_callback_data_stays_within_telegram_limit(self):
        token = self.section._short_token()
        markup = self.section._repost_gallery_markup(token, 98, 100, False, True)
        callback_data = [
            button.callback_data
            for row in markup.keyboard
            for button in row
        ]
        self.assertTrue(callback_data)
        self.assertLessEqual(max(map(len, callback_data)), 64)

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

    def test_pending_private_session_precedes_admin_panel_for_text(self):
        user_id = 987654321
        message = SimpleNamespace(
            text="sessionid=synthetic-session-value-123456",
            from_user=SimpleNamespace(id=user_id, language_code="ar"),
            chat=SimpleNamespace(id=user_id, type="private"),
        )
        pending = bot.PRIVATE_SECTION.pending_sessions
        previous = pending.get(user_id)
        pending[user_id] = 10**20
        try:
            with patch.object(
                bot.PRIVATE_SECTION, "handle_message", new_callable=AsyncMock, return_value=True
            ) as private_handle, patch.object(
                bot.ADMIN_PANEL, "handle_message", new_callable=AsyncMock, return_value=True
            ) as admin_handle:
                asyncio.run(bot.handle_username_message(message))
            private_handle.assert_awaited_once_with(message, message.text)
            admin_handle.assert_not_awaited()
        finally:
            if previous is None:
                pending.pop(user_id, None)
            else:
                pending[user_id] = previous

    def test_pending_private_session_precedes_admin_panel_for_document(self):
        user_id = 987654322
        message = SimpleNamespace(
            document=SimpleNamespace(file_id="synthetic-session-file", file_name="cookies.json"),
            from_user=SimpleNamespace(id=user_id, language_code="ar"),
            chat=SimpleNamespace(id=user_id, type="private"),
        )
        pending = bot.PRIVATE_SECTION.pending_sessions
        previous = pending.get(user_id)
        pending[user_id] = 10**20
        try:
            with patch.object(
                bot.PRIVATE_SECTION, "handle_document", new_callable=AsyncMock, return_value=True
            ) as private_handle, patch.object(
                bot.ADMIN_PANEL, "handle_document", new_callable=AsyncMock, return_value=True
            ) as admin_handle:
                asyncio.run(bot.handle_private_section_document(message))
            private_handle.assert_awaited_once_with(message)
            admin_handle.assert_not_awaited()
        finally:
            if previous is None:
                pending.pop(user_id, None)
            else:
                pending[user_id] = previous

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
