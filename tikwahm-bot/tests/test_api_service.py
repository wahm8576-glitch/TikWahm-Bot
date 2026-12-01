import asyncio
import os
import sys
import time
import unittest
from pathlib import Path

import httpx
from fastapi import FastAPI

os.environ.setdefault("BOT_TOKEN", "123456:unit-test-token-not-for-network-use")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api_service
import bot


class SignedAPIKeyTests(unittest.TestCase):
    def setUp(self):
        self.secret = api_service.derive_signing_secret("test-bot-token")

    def test_key_is_signed_user_bound_and_expires_after_one_day(self):
        key, expires_at = api_service.issue_api_key(123456, self.secret, now=1_700_000_000)
        claims = api_service.verify_api_key(key, self.secret, now=1_700_000_000)
        self.assertIsNotNone(claims)
        self.assertEqual(expires_at, 1_700_000_000 + 24 * 60 * 60)
        self.assertEqual(claims["exp"], expires_at)
        self.assertNotIn("123456", key)
        self.assertIsNone(api_service.verify_api_key(key, self.secret, now=expires_at))

    def test_tampered_key_and_wrong_signer_are_rejected(self):
        key, _ = api_service.issue_api_key(123456, self.secret)
        self.assertIsNone(api_service.verify_api_key(key + "x", self.secret))
        self.assertIsNone(api_service.verify_api_key(key, api_service.derive_signing_secret("other-token")))

    def test_non_numeric_telegram_id_is_rejected(self):
        with self.assertRaises(ValueError):
            api_service.issue_api_key("not-a-user-id", self.secret)


class APIRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        api_service.reset_rate_limits_for_tests()
        self.secret = api_service.derive_signing_secret("route-test-token")
        self.profile_calls = []
        self.list_calls = []
        self.video_calls = []
        self.metadata_calls = []
        video_bytes = b"\x00\x00\x00\x18ftypisom" + (b"x" * 32)

        async def profile_lookup(username):
            self.profile_calls.append(username)
            return {
                "data": {
                    "username": username,
                    "display_name": "Public account",
                    "followers": 42,
                    "account_type": "public",
                },
                "source": "test fixture",
                "cache_hit": False,
            }

        async def social_lookup(username, list_kind, limit):
            self.list_calls.append((username, list_kind, limit))
            return {
                "data": [
                    {"username": "person1", "display_name": "Person One", "avatar_url": None}
                ][:limit],
                "source": "test list fixture",
                "cache_hit": True,
            }

        async def video_download(url):
            self.video_calls.append(url)
            if "sourcefail" in url:
                raise api_service.APIUpstreamError("private upstream detail")
            if "badmp4" in url:
                return b"not-an-mp4-file"
            return video_bytes

        async def video_metadata(url):
            self.metadata_calls.append(url)
            if "sourcefail" in url:
                raise api_service.APIUpstreamError("private source detail")
            if "badtype" in url:
                return {"type": "image", "title": "not a video"}
            return {
                "type": "video",
                "title": "Public caption",
                "media_url": "https://cdn.example.invalid/private-signed-url",
                "session": "must-not-leak",
            }

        self.app = FastAPI()
        self.app.include_router(api_service.create_api_router(
            self.secret,
            profile_lookup,
            social_lookup,
            video_download=video_download,
            video_url_validator=lambda url: bot._extract_tiktok_video_url(url) == url,
            video_metadata_lookup=video_metadata,
        ))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="https://test.local",
        )
        self.api_key, _ = api_service.issue_api_key(777, self.secret)
        self.headers = {"X-API-Key": self.api_key}

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_profile_requires_key_and_does_not_call_upstream_when_missing(self):
        response = await self.client.get("/api/v1/profile/sample")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.profile_calls, [])

    async def test_profile_responds_with_allowlisted_data_and_metadata(self):
        response = await self.client.get("/api/v1/profile/@sample", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["data"]["username"], "sample")
        self.assertEqual(payload["data"]["followers"], 42)
        self.assertEqual(payload["meta"]["source"], "test fixture")
        self.assertIn("fetched_at", payload["meta"])
        self.assertEqual(self.profile_calls, ["sample"])

    async def test_list_route_caps_limit_and_calls_upstream(self):
        response = await self.client.get(
            "/api/v1/profile/sample/followers?limit=3", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.list_calls, [("sample", "followers", 3)])
        self.assertEqual(response.json()["data"][0]["username"], "person1")

        too_many = await self.client.get(
            "/api/v1/profile/sample/following?limit=4", headers=self.headers
        )
        self.assertEqual(too_many.status_code, 422)

    async def test_account_search_accepts_username_and_profile_url(self):
        by_username = await self.client.get(
            "/api/v1/search/accounts?q=%40sample", headers=self.headers
        )
        by_url = await self.client.get(
            "/api/v1/search/accounts",
            params={"q": "https://www.tiktok.com/@sample"},
            headers=self.headers,
        )
        self.assertEqual(by_username.status_code, 200)
        self.assertEqual(by_url.status_code, 200)
        self.assertEqual(by_url.json()["data"]["username"], "sample")
        self.assertEqual(by_url.json()["meta"]["search_type"], "public username lookup")
        self.assertEqual(self.profile_calls, ["sample", "sample"])

    async def test_account_search_rejects_non_tiktok_urls(self):
        response = await self.client.get(
            "/api/v1/search/accounts",
            params={"q": "https://example.com/@sample"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.profile_calls, [])

    async def test_video_download_requires_key_and_returns_mp4_attachment(self):
        payload = {"url": "https://www.tiktok.com/@demo/video/123456"}
        unauthorized = await self.client.post("/api/v1/media/video", json=payload)
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(self.video_calls, [])

        response = await self.client.post(
            "/api/v1/media/video", json=payload, headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "video/mp4")
        self.assertIn("attachment", response.headers["content-disposition"])
        self.assertEqual(response.content[4:8], b"ftyp")
        self.assertEqual(self.video_calls, [payload["url"]])

    async def test_video_download_rejects_untrusted_or_nonvideo_links(self):
        for url in (
            "https://example.com/video/123",
            "https://www.tiktok.com/@demo",
            "https://www.tiktok.com.evil.invalid/@demo/video/123",
        ):
            with self.subTest(url=url):
                response = await self.client.post(
                    "/api/v1/media/video", json={"url": url}, headers=self.headers
                )
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.video_calls, [])

    async def test_video_download_maps_source_and_payload_errors(self):
        source_failure = await self.client.post(
            "/api/v1/media/video",
            json={"url": "https://www.tiktok.com/@sourcefail/video/123"},
            headers=self.headers,
        )
        self.assertEqual(source_failure.status_code, 503)
        self.assertNotIn("private upstream detail", source_failure.text)

        bad_payload = await self.client.post(
            "/api/v1/media/video",
            json={"url": "https://www.tiktok.com/@badmp4/video/123"},
            headers=self.headers,
        )
        self.assertEqual(bad_payload.status_code, 502)

    async def test_video_metadata_requires_key_and_returns_only_public_allowlisted_fields(self):
        payload = {"url": "https://www.tiktok.com/@demo/video/123456"}
        unauthorized = await self.client.post("/api/v1/media/video/metadata", json=payload)
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(self.metadata_calls, [])

        response = await self.client.post(
            "/api/v1/media/video/metadata", json=payload, headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["data"], {"type": "video", "title": "Public caption"})
        self.assertEqual(result["meta"]["source"], "TikWahm public video source")
        self.assertNotIn("cdn.example.invalid", response.text)
        self.assertNotIn("must-not-leak", response.text)
        self.assertEqual(self.metadata_calls, [payload["url"]])

    async def test_video_metadata_rejects_invalid_urls_and_maps_source_failures(self):
        invalid = await self.client.post(
            "/api/v1/media/video/metadata",
            json={"url": "https://example.com/video/123"},
            headers=self.headers,
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(self.metadata_calls, [])

        source_failure = await self.client.post(
            "/api/v1/media/video/metadata",
            json={"url": "https://www.tiktok.com/@sourcefail/video/123"},
            headers=self.headers,
        )
        self.assertEqual(source_failure.status_code, 503)
        self.assertNotIn("private source detail", source_failure.text)

        invalid_type = await self.client.post(
            "/api/v1/media/video/metadata",
            json={"url": "https://www.tiktok.com/@badtype/video/123"},
            headers=self.headers,
        )
        self.assertEqual(invalid_type.status_code, 502)

    async def test_invalid_key_is_rejected(self):
        response = await self.client.get(
            "/api/v1/profile/sample", headers={"X-API-Key": "invalid"}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.profile_calls, [])

    async def test_rate_limit_is_per_user_subject(self):
        api_service.reset_rate_limits_for_tests()
        second_key, _ = api_service.issue_api_key(777, self.secret)
        second_headers = {"X-API-Key": second_key}
        statuses = []
        for index in range(api_service.API_RATE_LIMIT + 1):
            headers = self.headers if index % 2 else second_headers
            response = await self.client.get("/api/v1/profile/sample", headers=headers)
            statuses.append(response.status_code)
        self.assertEqual(statuses[:-1], [200] * api_service.API_RATE_LIMIT)
        self.assertEqual(statuses[-1], 429)
        self.assertIn("Retry-After", response.headers)

    async def test_openapi_declares_api_key_security(self):
        schema = self.app.openapi()
        security = schema["components"]["securitySchemes"]["TikWahmApiKey"]
        self.assertEqual(security["type"], "apiKey")
        self.assertEqual(security["in"], "header")
        self.assertEqual(security["name"], "X-API-Key")
        self.assertIn("/api/v1/search/accounts", schema["paths"])
        self.assertIn("/api/v1/media/video", schema["paths"])
        self.assertIn("/api/v1/media/video/metadata", schema["paths"])

    async def test_docs_describe_supported_and_unsupported_media(self):
        docs = api_service.api_docs_html()
        self.assertIn("/api/v1/search/accounts?q=", docs)
        self.assertIn("/api/v1/media/video", docs)
        self.assertIn("/api/v1/media/video/metadata", docs)
        self.assertIn("تنزيل الصور والستوري غير متاح", docs)
        self.assertIn("tikwahm-bot-new.onrender.com", docs)


class PublicProfileAllowlistTests(unittest.TestCase):
    def test_profile_allowlist_drops_private_region_security_and_untrusted_avatar(self):
        result = bot._api_public_profile("sample", {
            "username": "sample",
            "fullname": "Public Name",
            "followers": "100",
            "userid": "123456",
            "private": False,
            "active_region": "PRIVATE_REGION",
            "registered_region": "PRIVATE_REGISTERED_REGION",
            "security": {"is_email": True},
            "email": "hidden@example.test",
            "profile": "https://example.test/avatar.jpg",
        })
        self.assertEqual(result["username"], "sample")
        self.assertEqual(result["followers"], 100)
        self.assertEqual(result["user_id"], "123456")
        self.assertEqual(result["account_type"], "public")
        self.assertIsNone(result["avatar_url"])
        serialized = str(result)
        for hidden in ("PRIVATE_REGION", "PRIVATE_REGISTERED_REGION", "hidden@example.test", "security"):
            self.assertNotIn(hidden, serialized)


if __name__ == "__main__":
    unittest.main()
