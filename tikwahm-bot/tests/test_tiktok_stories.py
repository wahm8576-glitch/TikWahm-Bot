import asyncio
import json
import os
import sys
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from PIL import Image

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot
import tiktok_stories


class FakeResponse:
    def __init__(self, data, content_type="application/json", status=200):
        self.data = data
        self.offset = 0
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(len(data))

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def getcode(self):
        return self.status

    def read(self, size=-1):
        if size < 0:
            size = len(self.data) - self.offset
        result = self.data[self.offset:self.offset + size]
        self.offset += len(result)
        return result


class FakeOpener:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.request = None
        self.timeout = None

    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        if self.error:
            raise self.error
        return self.response


def image_bytes():
    output = BytesIO()
    Image.new("RGB", (12, 12), "blue").save(output, "JPEG")
    return output.getvalue()


def message(text="@public_demo", user_id=505, language="ar"):
    return SimpleNamespace(
        text=text,
        message_id=101,
        chat=SimpleNamespace(id=505, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", language_code=language),
    )


def callback(data="download:stories"):
    return SimpleNamespace(
        id="callback",
        data=data,
        from_user=SimpleNamespace(id=505, language_code="ar"),
        message=SimpleNamespace(
            message_id=202,
            chat=SimpleNamespace(id=505, type="private"),
        ),
    )


class StoryRequestAndParsingTests(unittest.TestCase):
    proxy = {"host": "proxy.example", "port": 8080, "username": "test", "password": "secret"}

    def test_request_uses_confirmed_endpoint_secuid_cookie_and_one_proxy(self):
        payload = {"status_code": 0, "itemList": []}
        opener = FakeOpener(FakeResponse(json.dumps(payload).encode()))
        with patch.object(tiktok_stories.urllib.request, "build_opener", return_value=opener):
            result = tiktok_stories.request_story_payload(
                "SECUID123", "public_demo", "sessionid=fake-test-cookie", self.proxy, timeout=17
            )
        self.assertEqual(result, payload)
        parsed = urlparse(opener.request.full_url)
        self.assertEqual(parsed.path, "/api/story/item_list")
        self.assertEqual(
            parse_qs(parsed.query),
            {"secUid": ["SECUID123"], "count": ["30"], "cursor": ["0"]},
        )
        self.assertEqual(opener.request.get_header("Cookie"), "sessionid=fake-test-cookie")
        self.assertEqual(opener.request.get_header("Referer"), "https://www.tiktok.com/@public_demo")
        self.assertEqual(opener.timeout, 17)

    def test_missing_session_fails_before_network(self):
        with patch.object(tiktok_stories.urllib.request, "build_opener") as build:
            with self.assertRaises(tiktok_stories.TikTokStoryError):
                tiktok_stories.request_story_payload("SECUID123", "public_demo", "", self.proxy)
        build.assert_not_called()

    def test_story_session_redirect_is_rejected_for_unrelated_host(self):
        handler = tiktok_stories._StoryAPIRedirectHandler()
        request = tiktok_stories.urllib.request.Request(
            "https://www.tiktok.com/api/story/item_list", headers={"Cookie": "sessionid=test"}
        )
        with self.assertRaises(tiktok_stories.TikTokStoryAccessBlocked):
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://example.org/collect"
            )

    def test_empty_proxy_pool_never_falls_back_to_direct_request(self):
        saved_pool = bot._PROXY_POOL
        bot._PROXY_POOL = []
        try:
            with self.assertRaises(tiktok_stories.TikTokStoryError):
                asyncio.run(bot._run_tiktok_story_request(lambda _proxy: self.fail("network called")))
        finally:
            bot._PROXY_POOL = saved_pool

    def test_access_denial_is_not_retryable(self):
        from urllib.error import HTTPError
        opener = FakeOpener(error=HTTPError("https://www.tiktok.com/api/story/item_list", 403, "Forbidden", {}, BytesIO(b"")))
        with patch.object(tiktok_stories.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(tiktok_stories.TikTokStoryAccessBlocked):
                tiktok_stories.request_story_payload("SECUID123", "public_demo", "sessionid=test", self.proxy)

    def test_extracts_only_explicit_image_story_media_and_keeps_order(self):
        payload = {
            "itemList": [
                {"id": "story-one", "imagePost": {"images": [
                    {"imageURL": {"urlList": [
                        "https://p16-common-sign.tiktokcdn-us.com/one.jpg",
                        "https://p19-common-sign.tiktokcdn-us.com/alternate.jpg",
                    ]}},
                    {"image_url": {"url_list": ["https://p16.tiktokcdn.com/two.jpg"]}},
                ]}},
                {"id": "video-story", "video": {"playAddr": "https://v16.tiktokcdn.com/video.mp4", "cover": "https://p16.tiktokcdn.com/cover.jpg"}},
                {"id": "untrusted", "images": ["https://example.org/not-a-tiktok-image.jpg"]},
            ]
        }
        self.assertEqual(
            tiktok_stories.extract_story_image_urls(payload),
            [
                "https://p16-common-sign.tiktokcdn-us.com/one.jpg",
                "https://p16.tiktokcdn.com/two.jpg",
            ],
        )

    def test_download_validates_image_and_does_not_forward_cookie(self):
        opener = FakeOpener(FakeResponse(image_bytes(), "image/jpeg"))
        with patch.object(tiktok_stories.urllib.request, "build_opener", return_value=opener):
            data, extension = tiktok_stories.download_story_image(
                "https://p16.tiktokcdn-us.com/story.jpg", self.proxy
            )
        self.assertEqual((data, extension), (image_bytes(), "jpg"))
        self.assertIsNone(opener.request.get_header("Cookie"))

    def test_profile_privacy_must_be_explicitly_public(self):
        self.assertTrue(bot._profile_is_public({"private": False}))
        self.assertFalse(bot._profile_is_public({"private": True}))
        self.assertTrue(bot._profile_is_public({"private": "false"}))
        self.assertIsNone(bot._profile_is_public({}))


class StoryBotFlowTests(unittest.TestCase):
    def setUp(self):
        self.saved = (
            bot._PROXY_POOL,
            bot._TIKTOK_STORY_PROXY_INDEX,
            bot._TIKTOK_STORY_PROXY_LOCK,
            bot._TIKTOK_STORY_PENDING,
            bot._TIKTOK_DOWNLOAD_PENDING,
            bot._TIKTOK_PHOTO_PENDING,
            bot._TIKTOK_DOWNLOAD_ACTIVE,
            bot.TIKTOK_STORY_SESSION_COOKIE,
        )
        bot._PROXY_POOL = [
            {"host": f"proxy-{index}", "port": 8000 + index,
             "username": "proxy-user", "password": "proxy-pass"}
            for index in range(3)
        ]
        bot._TIKTOK_STORY_PROXY_INDEX = 0
        bot._TIKTOK_STORY_PROXY_LOCK = asyncio.Lock()
        bot._TIKTOK_STORY_PENDING = {}
        bot._TIKTOK_DOWNLOAD_PENDING = {}
        bot._TIKTOK_PHOTO_PENDING = {}
        bot._TIKTOK_DOWNLOAD_ACTIVE = set()
        bot.TIKTOK_STORY_SESSION_COOKIE = "sessionid=fake-test-cookie"

    def tearDown(self):
        (
            bot._PROXY_POOL,
            bot._TIKTOK_STORY_PROXY_INDEX,
            bot._TIKTOK_STORY_PROXY_LOCK,
            bot._TIKTOK_STORY_PENDING,
            bot._TIKTOK_DOWNLOAD_PENDING,
            bot._TIKTOK_PHOTO_PENDING,
            bot._TIKTOK_DOWNLOAD_ACTIVE,
            bot.TIKTOK_STORY_SESSION_COOKIE,
        ) = self.saved

    def run_async(self, awaitable):
        return asyncio.run(awaitable)

    def test_proxy_advances_only_after_connection_failure_and_stays_after_success(self):
        seen = []

        def request(proxy):
            seen.append(proxy["host"])
            if len(seen) == 1:
                raise tiktok_stories.TikTokStoryRetryable("timeout")
            return "ok"

        self.assertEqual(self.run_async(bot._run_tiktok_story_request(request)), "ok")
        self.assertEqual(seen, ["proxy-0", "proxy-1"])
        self.assertEqual(bot._TIKTOK_STORY_PROXY_INDEX, 1)
        self.assertEqual(self.run_async(bot._run_tiktok_story_request(lambda proxy: proxy["host"])), "proxy-1")
        self.assertEqual(bot._TIKTOK_STORY_PROXY_INDEX, 1)

    def test_access_block_does_not_rotate_or_retry(self):
        seen = []

        def blocked(proxy):
            seen.append(proxy["host"])
            raise tiktok_stories.TikTokStoryAccessBlocked("403")

        with self.assertRaises(tiktok_stories.TikTokStoryAccessBlocked):
            self.run_async(bot._run_tiktok_story_request(blocked))
        self.assertEqual(seen, ["proxy-0"])
        self.assertEqual(bot._TIKTOK_STORY_PROXY_INDEX, 0)

    def test_private_profile_is_rejected_without_trying_another_source(self):
        with patch.object(
            bot, "_request_story_profile_from_fintok",
            return_value={"status": "ok", "data": {"username": "private_demo", "private": True}},
        ) as lookup:
            with self.assertRaisesRegex(tiktok_stories.TikTokStoryError, "private"):
                self.run_async(bot._lookup_public_tiktok_account_for_story("private_demo"))
        lookup.assert_called_once()

    def test_profile_without_explicit_visibility_is_rejected(self):
        with patch.object(
            bot, "_request_story_profile_from_fintok",
            return_value={"status": "ok", "data": {"username": "unknown_demo", "secUid": "SECUID"}},
        ):
            with self.assertRaisesRegex(tiktok_stories.TikTokStoryError, "visibility"):
                self.run_async(bot._lookup_public_tiktok_account_for_story("unknown_demo"))

    def test_story_callback_prompts_for_username_and_sets_separate_pending_state(self):
        call = callback()
        with patch.object(bot.bot, "answer_callback_query", new_callable=AsyncMock), \
             patch.object(bot.bot, "send_message", new_callable=AsyncMock) as send:
            self.run_async(bot.request_tiktok_story_username(call))
        self.assertIn((505, 505), bot._TIKTOK_STORY_PENDING)
        self.assertNotIn((505, 505), bot._TIKTOK_PHOTO_PENDING)
        self.assertNotIn((505, 505), bot._TIKTOK_DOWNLOAD_PENDING)
        self.assertIsInstance(send.await_args.kwargs["reply_markup"], bot.types.ForceReply)
        self.assertIn("القصص الصورية فقط", send.await_args.kwargs["text"])

    def test_pending_story_username_routes_to_story_processor_only(self):
        msg = message("@public_demo")
        bot._TIKTOK_STORY_PENDING[(505, 505)] = 1234567890
        with patch.object(bot.PRIVATE_SECTION, "handle_message", new_callable=AsyncMock, return_value=False), \
             patch.object(bot, "_process_tiktok_story_message", new_callable=AsyncMock) as process, \
             patch.object(bot, "_process_tiktok_photo_message", new_callable=AsyncMock) as photo:
            self.run_async(bot.handle_username_message(msg))
        process.assert_awaited_once_with(msg, "public_demo")
        photo.assert_not_awaited()
        self.assertNotIn((505, 505), bot._TIKTOK_STORY_PENDING)

    def test_story_delivery_sends_images_and_never_sends_video(self):
        msg = message(language="en")
        status = SimpleNamespace(message_id=404)
        with patch.dict(bot._USER_LANGUAGE_OVERRIDES, {505: "en"}), \
             patch.object(bot, "_fetch_public_tiktok_story_images", new_callable=AsyncMock,
                          return_value=("public_demo", ["image-one", "image-two"])), \
             patch.object(bot, "_run_tiktok_story_request", new_callable=AsyncMock,
                          return_value=(image_bytes(), "jpg")), \
             patch.object(bot.bot, "send_message", new_callable=AsyncMock, return_value=status), \
             patch.object(bot.bot, "edit_message_text", new_callable=AsyncMock) as edit, \
             patch.object(bot.bot, "send_photo", new_callable=AsyncMock) as send_photo, \
             patch.object(bot.bot, "send_video", new_callable=AsyncMock) as send_video:
            result = self.run_async(bot._process_tiktok_story_message(msg, "public_demo"))
        self.assertTrue(result)
        self.assertEqual(send_photo.await_count, 2)
        self.assertFalse(send_video.await_count)
        self.assertEqual(
            [entry.kwargs["photo"].file_name for entry in send_photo.await_args_list],
            ["tiktok_story_1.jpg", "tiktok_story_2.jpg"],
        )
        self.assertIn("Sent 2 public image story", edit.await_args.kwargs["text"])
        self.assertNotIn((505, 505), bot._TIKTOK_DOWNLOAD_ACTIVE)


if __name__ == "__main__":
    unittest.main()
