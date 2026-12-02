import asyncio
import json
import os
import sys
import time
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

from PIL import Image

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


class FakeResponse:
    def __init__(self, data, content_type="application/json"):
        self.stream = BytesIO(data)
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(len(data))

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self.stream.read(size)


def message(text="", user_id=505):
    return SimpleNamespace(text=text, message_id=101,
                           chat=SimpleNamespace(id=505, type="private"),
                           from_user=SimpleNamespace(id=user_id, first_name="Test", language_code="ar"))


def call(data="download:photos"):
    return SimpleNamespace(id="callback", data=data,
                           from_user=SimpleNamespace(id=505, language_code="ar"),
                           message=SimpleNamespace(message_id=202, chat=SimpleNamespace(id=505, type="private")))


def image_bytes():
    output = BytesIO()
    Image.new("RGB", (10, 10), "red").save(output, "JPEG")
    return output.getvalue()


class TikTokPhotoDownloadTests(unittest.TestCase):
    def setUp(self):
        self.saved = (bot._TIKTOK_PHOTO_PENDING, bot._TIKTOK_DOWNLOAD_PENDING,
                      bot._TIKTOK_STORY_PENDING, bot._TIKTOK_DOWNLOAD_ACTIVE,
                      bot._USER_LANGUAGE_OVERRIDES)
        bot._TIKTOK_PHOTO_PENDING = {}
        bot._TIKTOK_DOWNLOAD_PENDING = {}
        bot._TIKTOK_STORY_PENDING = {}
        bot._TIKTOK_DOWNLOAD_ACTIVE = set()
        bot._USER_LANGUAGE_OVERRIDES = {}

    def tearDown(self):
        (bot._TIKTOK_PHOTO_PENDING, bot._TIKTOK_DOWNLOAD_PENDING,
         bot._TIKTOK_STORY_PENDING, bot._TIKTOK_DOWNLOAD_ACTIVE,
         bot._USER_LANGUAGE_OVERRIDES) = self.saved

    def run_async(self, awaitable):
        return asyncio.run(awaitable)

    def test_extracts_photo_full_link_and_short_link_only_from_tiktok(self):
        url = "https://www.tiktok.com/@demo/photo/123456?lang=en"
        self.assertEqual(bot._extract_tiktok_photo_url(url), url)
        self.assertEqual(bot._extract_tiktok_photo_url("https://vt.tiktok.com/ZSsmB1SrD"), "https://vt.tiktok.com/ZSsmB1SrD")
        self.assertIsNone(bot._extract_tiktok_photo_url("https://tiktok.com.evil.test/@demo/photo/123"))
        self.assertIsNone(bot._extract_tiktok_photo_url("https://www.tiktok.com/@demo"))
        self.assertIsNone(bot._extract_tiktok_video_url(url))

    def test_photo_mode_uses_observed_endpoint_and_preserves_image_order(self):
        urls = ["https://p19-common-sign.tiktokcdn-us.com/a.jpeg", "https://p16-common-sign.tiktokcdn-us.com/b.jpeg"]
        response = FakeResponse(json.dumps({"type": "images", "images": urls}).encode())
        with patch.object(bot.urllib.request, "urlopen", return_value=response) as open_url:
            result = bot._request_tiktok_photo_details("https://vt.tiktok.com/ZSsmB1SrD")
        self.assertEqual(result, urls)
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, bot.TIKTOK_DOWNLOAD_ENDPOINT)
        self.assertEqual(request.get_header("Origin"), "https://fintok.pages.dev")
        self.assertEqual(request.get_header("Referer"), "https://fintok.pages.dev/download/")
        self.assertEqual(parse_qs(request.data.decode()), {"urlInput": ["https://vt.tiktok.com/ZSsmB1SrD"]})

    def test_video_result_is_not_treated_as_images(self):
        with patch.object(bot.urllib.request, "urlopen", return_value=FakeResponse(b'{"type":"video"}')):
            with self.assertRaisesRegex(bot._TikTokPhotoDownloadError, "كفيديو"):
                bot._request_tiktok_photo_details("https://vt.tiktok.com/ZSsmB1SrD")

    def test_rejects_empty_oversize_and_untrusted_image_lists(self):
        bad_lists = [[], ["https://example.com/image.jpg"], ["https://p19.tiktokcdn-us.com/a.jpg"] * 36]
        for images in bad_lists:
            with self.subTest(images=images), patch.object(bot.urllib.request, "urlopen", return_value=FakeResponse(json.dumps({"type": "images", "images": images}).encode())):
                with self.assertRaises(bot._TikTokPhotoDownloadError):
                    bot._request_tiktok_photo_details("https://vt.tiktok.com/ZSsmB1SrD")

    def test_download_verifies_bytes_and_rejects_untrusted_urls_and_invalid_images(self):
        valid = FakeResponse(image_bytes(), "image/jpeg")
        opener = SimpleNamespace(open=lambda *args, **kwargs: valid)
        with patch.object(bot.urllib.request, "build_opener", return_value=opener):
            data, ext = bot._download_tiktok_photo("https://p19.tiktokcdn-us.com/a.jpg")
        self.assertEqual((data, ext), (image_bytes(), "jpg"))
        with patch.object(bot.urllib.request, "build_opener") as build:
            with self.assertRaises(bot._TikTokPhotoDownloadError):
                bot._download_tiktok_photo("https://example.com/a.jpg")
            build.assert_not_called()
        invalid = FakeResponse(b"not an image", "image/jpeg")
        with patch.object(bot.urllib.request, "build_opener", return_value=SimpleNamespace(open=lambda *args, **kwargs: invalid)):
            with self.assertRaises(bot._TikTokPhotoDownloadError):
                bot._download_tiktok_photo("https://p19.tiktokcdn-us.com/a.jpg")

    def test_redirect_to_untrusted_host_is_rejected(self):
        handler = bot._TikTokPhotoRedirectHandler()
        with self.assertRaises(bot._TikTokPhotoDownloadError):
            handler.redirect_request(None, None, 302, "Found", {}, "https://127.0.0.1/private")

    def test_photo_button_asks_for_link_and_clears_video_state(self):
        bot._TIKTOK_DOWNLOAD_PENDING[(505, 505)] = time.monotonic() + 60
        with patch.object(bot.bot, "answer_callback_query", new_callable=AsyncMock), patch.object(bot.bot, "send_message", new_callable=AsyncMock) as send:
            self.run_async(bot.request_tiktok_photo_link(call()))
        self.assertGreater(bot._TIKTOK_PHOTO_PENDING[(505, 505)], time.monotonic())
        self.assertNotIn((505, 505), bot._TIKTOK_DOWNLOAD_PENDING)
        self.assertIsInstance(send.await_args.kwargs["reply_markup"], bot.types.ForceReply)
        self.assertIn("صور TikTok", send.await_args.kwargs["text"])

    def test_video_button_clears_photo_state(self):
        bot._TIKTOK_PHOTO_PENDING[(505, 505)] = time.monotonic() + 60
        with patch.object(bot.bot, "answer_callback_query", new_callable=AsyncMock), patch.object(bot.bot, "send_message", new_callable=AsyncMock):
            self.run_async(bot.request_tiktok_video_link(call("download:video")))
        self.assertNotIn((505, 505), bot._TIKTOK_PHOTO_PENDING)
        self.assertIn((505, 505), bot._TIKTOK_DOWNLOAD_PENDING)

    def test_pending_photo_routes_only_to_photo_processor(self):
        msg = message("https://www.tiktok.com/@demo/photo/123456")
        bot._TIKTOK_PHOTO_PENDING[(505, 505)] = time.monotonic() + 60
        with patch.object(bot, "_process_tiktok_photo_message", new_callable=AsyncMock) as photo, patch.object(bot, "_process_tiktok_video_message", new_callable=AsyncMock) as video:
            self.run_async(bot.handle_username_message(msg))
        photo.assert_awaited_once_with(msg, msg.text)
        video.assert_not_awaited()
        self.assertNotIn((505, 505), bot._TIKTOK_PHOTO_PENDING)

    def test_processor_sends_every_image_in_source_order(self):
        urls = ["https://p19.tiktokcdn-us.com/a.jpg", "https://p19.tiktokcdn-us.com/b.jpg"]
        msg = message("https://vt.tiktok.com/ZSsmB1SrD")
        with patch.object(bot, "_request_tiktok_photo_details", return_value=urls), patch.object(bot, "_download_tiktok_photo", side_effect=[(b"first", "jpg"), (b"second", "jpg")]), patch.object(bot.bot, "send_message", new_callable=AsyncMock, return_value=SimpleNamespace(message_id=404)), patch.object(bot.bot, "edit_message_text", new_callable=AsyncMock) as edit, patch.object(bot.bot, "send_photo", new_callable=AsyncMock) as send:
            result = self.run_async(bot._process_tiktok_photo_message(msg, msg.text))
        self.assertTrue(result)
        self.assertEqual(send.await_count, 2)
        self.assertEqual([entry.kwargs["photo"].file_name for entry in send.await_args_list], ["tiktok_photo_1.jpg", "tiktok_photo_2.jpg"])
        self.assertIn("2 صورة", edit.await_args.kwargs["text"])
        self.assertNotIn((505, 505), bot._TIKTOK_DOWNLOAD_ACTIVE)

    def test_processor_reports_partial_delivery(self):
        msg = message("https://vt.tiktok.com/ZSsmB1SrD")
        with patch.object(bot, "_request_tiktok_photo_details", return_value=["first", "second"]), patch.object(bot, "_download_tiktok_photo", side_effect=[(b"first", "jpg"), bot._TikTokPhotoDownloadError("تعذر تنزيل الصورة")]), patch.object(bot.bot, "send_message", new_callable=AsyncMock, return_value=SimpleNamespace(message_id=404)), patch.object(bot.bot, "edit_message_text", new_callable=AsyncMock) as edit, patch.object(bot.bot, "send_photo", new_callable=AsyncMock) as send:
            result = self.run_async(bot._process_tiktok_photo_message(msg, msg.text))
        self.assertFalse(result)
        self.assertEqual(send.await_count, 1)
        self.assertIn("أُرسلت 1 صورة قبل التوقف", edit.await_args.kwargs["text"])

    def test_story_button_requests_a_public_username(self):
        with patch.object(bot.bot, "answer_callback_query", new_callable=AsyncMock), \
             patch.object(bot.bot, "send_message", new_callable=AsyncMock) as send:
            self.run_async(bot.request_tiktok_story_username(call("download:stories")))
        self.assertIn((505, 505), bot._TIKTOK_STORY_PENDING)
        self.assertIsInstance(send.await_args.kwargs["reply_markup"], bot.types.ForceReply)
        self.assertIn("القصص الصورية فقط", send.await_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()
