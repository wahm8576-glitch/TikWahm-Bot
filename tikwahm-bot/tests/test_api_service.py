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

        self.app = FastAPI()
        self.app.include_router(api_service.create_api_router(
            self.secret, profile_lookup, social_lookup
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

    async def test_invalid_key_is_rejected(self):
        response = await self.client.get(
            "/api/v1/profile/sample", headers={"X-API-Key": "invalid"}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.profile_calls, [])

    async def test_rate_limit_is_per_key(self):
        api_service.reset_rate_limits_for_tests()
        statuses = []
        for _ in range(api_service.API_RATE_LIMIT + 1):
            response = await self.client.get("/api/v1/profile/sample", headers=self.headers)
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
