"""Short-lived TikTok account actions used by the private section of TikWahm.

Credentials are held only by the in-memory requests.Session owned by the bot
process. This module never persists, prints, or returns raw cookie values.
"""

import json
import logging
import re
from urllib.parse import quote

import requests


TIKTOK_BASE_URL = "https://www.tiktok.com"
REQUEST_TIMEOUT_SECONDS = 15
MAX_VIDEO_ID_LENGTH = 25
LOGGER = logging.getLogger("tikwahm.private_actions")
ALLOWED_COOKIE_NAMES = frozenset(
    {
        "sessionid",
        "sessionid_ss",
        "sid_tt",
        "sid_guard",
        "uid_tt",
        "uid_tt_ss",
        "sid_ucp_v1",
        "ssid_ucp_v1",
        "passport_auth_status",
        "passport_auth_status_ss",
        "passport_csrf_token",
        "passport_csrf_token_default",
        "tt_chain_token",
        "tt_csrf_token",
        "msToken",
        "ttwid",
        "odin_tt",
        "d_ticket",
    }
)


COOKIE_NAME_MAP = {name.casefold(): name for name in ALLOWED_COOKIE_NAMES}
COOKIE_NAME_MAP["session_key"] = "sessionid"


def _canonical_cookie_name(name):
    if not isinstance(name, str):
        return ""
    return COOKIE_NAME_MAP.get(name.strip().casefold(), "")


def _safe_cookie_value(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > 16_384 or any(ch in value for ch in "\r\n;"):
        return ""
    return value


def _add_cookie(cookies, name, value):
    canonical_name = _canonical_cookie_name(name)
    if not canonical_name:
        return
    value = _safe_cookie_value(value)
    if value:
        cookies.setdefault(canonical_name, value)


def _collect_json_cookies(obj, cookies):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _canonical_cookie_name(key):
                _add_cookie(cookies, key, value)
        name = next(
            (value for key, value in obj.items() if isinstance(key, str) and key.casefold() == "name"),
            None,
        )
        value = next(
            (value for key, value in obj.items() if isinstance(key, str) and key.casefold() == "value"),
            None,
        )
        if isinstance(name, str) and isinstance(value, str):
            _add_cookie(cookies, name, value)
        for value in obj.values():
            if isinstance(value, (dict, list)):
                _collect_json_cookies(value, cookies)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, (dict, list)):
                _collect_json_cookies(value, cookies)


def parse_auth_input(raw_text):
    """Parse a TikTok session ID or cookie export, retaining TikTok cookies only."""
    text = str(raw_text or "").strip()
    if not text or len(text) > 100_000:
        raise ValueError("invalid_session_format")

    cookies = {}
    if text.startswith(("{", "[")):
        try:
            _collect_json_cookies(json.loads(text), cookies)
        except (ValueError, TypeError):
            pass

    for line in text.splitlines():
        clean = line.lstrip("\ufeff").strip()
        if not clean or clean.startswith("#"):
            continue
        cookie_header = re.match(
            r"(?i)^cookie\s*header(?:\s*\([^)]*\))?\s*[:=]\s*(.*)$", clean
        )
        if cookie_header:
            clean = cookie_header.group(1).strip()
        elif clean.lower().startswith("cookie:"):
            clean = clean.split(":", 1)[1].strip()
        session_label = re.match(
            r"(?i)^(?:session\s*id|session_key)\s*[:=]\s*(\S+)$", clean
        )
        if session_label:
            _add_cookie(cookies, "sessionid", session_label.group(1))
            continue
        for part in clean.split(";"):
            part = part.strip()
            if "=" not in part:
                if ":" in part:
                    name, value = part.split(":", 1)
                    if _canonical_cookie_name(name):
                        _add_cookie(cookies, name, value)
                continue
            name, value = part.split("=", 1)
            _add_cookie(cookies, name, value)

    if not cookies and "=" not in text:
        session_id = re.sub(r"\s+", "", text)
        if len(session_id) >= 16 and re.fullmatch(r"[A-Za-z0-9_%-]+", session_id):
            _add_cookie(cookies, "sessionid", session_id)

    session_id = cookies.get("sessionid") or cookies.get("sessionid_ss")
    if not session_id:
        raise ValueError("invalid_session_format")
    cookies.setdefault("sessionid", session_id)
    cookies.setdefault("sessionid_ss", session_id)
    return {"cookies": cookies, "count": len(cookies)}


def extract_video_ids_from_text(text, limit=10):
    """Extract unique TikTok video IDs from links or explicit numeric IDs."""
    text = str(text or "")
    found = []
    for video_id in re.findall(r"/video/(\d{10,25})", text):
        if video_id not in found:
            found.append(video_id)
    for video_id in re.findall(r"\b(\d{15,25})\b", text):
        if video_id not in found:
            found.append(video_id)
    return found[: max(0, int(limit))]


class TikTokManager:
    """A single user's temporary authenticated TikTok HTTP session."""

    def __init__(self, cookies):
        if not isinstance(cookies, dict) or not cookies.get("sessionid"):
            raise ValueError("invalid_session_format")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 "
                    "Mobile/15E148 Safari/604.1"
                ),
                "Referer": f"{TIKTOK_BASE_URL}/",
                "Origin": TIKTOK_BASE_URL,
                "Accept": "application/json, text/plain, */*",
            }
        )
        for name, value in cookies.items():
            if name in ALLOWED_COOKIE_NAMES and _safe_cookie_value(value):
                self.session.cookies.set(name, value, domain=".tiktok.com")
        csrf = cookies.get("tt_csrf_token")
        if csrf:
            self.session.headers["x-secsdk-csrf-token"] = csrf
        self._closed = False

    def close(self):
        """Best-effort removal of session credentials from this process object."""
        self.session.headers.pop("x-secsdk-csrf-token", None)
        try:
            self.session.cookies.clear()
        except Exception:
            pass
        self.session.close()
        self._closed = True

    @staticmethod
    def _response_json(response):
        if getattr(response, "status_code", 0) != 200:
            return None
        try:
            value = response.json()
        except Exception:
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _as_bool(value):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.strip().casefold() in {"1", "true", "yes", "y"}
        return False

    def get_account_info(self):
        """Verify the session and return only a display name and account handle."""
        if self._closed:
            return {"valid": False}
        for endpoint in (
            "/passport/web/account/info/",
            "/passport/web/user/info/",
        ):
            try:
                response = self.session.get(
                    f"{TIKTOK_BASE_URL}{endpoint}", timeout=REQUEST_TIMEOUT_SECONDS
                )
                payload = self._response_json(response)
            except Exception:
                payload = None
            if not payload:
                continue
            data = payload.get("data")
            if not isinstance(data, dict):
                continue
            status_code = payload.get("status_code", payload.get("statusCode"))
            message = str(payload.get("message") or payload.get("status_msg") or "").strip().casefold()
            success = message == "success" or status_code in (0, "0")
            if not success:
                explicit_failure = (
                    status_code not in (None, "", 0, "0")
                    or message not in {"", "success", "ok"}
                )
                # Some valid sessions return an account identity from this
                # endpoint without the usual success marker. Accept only a
                # clean HTTP-200 identity response, and never override an
                # explicit API error.
                compatibility_fallback = (
                    endpoint == "/passport/web/user/info/"
                    and not explicit_failure
                )
                if not compatibility_fallback:
                    continue
            user_id = str(data.get("user_id_str") or data.get("user_id") or "")
            username = str(data.get("username") or "").strip().lstrip("@")
            if not user_id and not username:
                continue
            display_name = str(
                data.get("screen_name") or data.get("name") or username or ""
            ).strip()
            if (not display_name or display_name.lower().startswith("user")) and username:
                try:
                    profile = self.session.get(
                        f"{TIKTOK_BASE_URL}/@{quote(username, safe='._-')}",
                        timeout=REQUEST_TIMEOUT_SECONDS,
                    )
                    if profile.status_code == 200:
                        match = re.search(
                            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
                            r'type="application/json">(.*?)</script>',
                            profile.text,
                            flags=re.DOTALL,
                        )
                        if match:
                            document = json.loads(match.group(1))
                            user = (
                                document.get("__DEFAULT_SCOPE__", {})
                                .get("webapp.user-detail", {})
                                .get("userInfo", {})
                                .get("user", {})
                            )
                            display_name = str(user.get("nickname") or display_name)
                except Exception:
                    pass
            return {
                "valid": True,
                "uid": user_id or "",
                "username": username,
                "name": display_name or username,
            }
        return {"valid": False}

    def get_sec_uid(self, uid, username=""):
        if uid and str(uid).startswith("MS4wLjABAAAA"):
            return str(uid)
        clean_user = str(username or "").strip().lstrip("@")
        if not clean_user or self._closed:
            return str(uid or "")
        try:
            response = self.session.get(
                f"{TIKTOK_BASE_URL}/@{quote(clean_user, safe='._-')}",
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code != 200:
                return str(uid or "")
            match = re.search(
                r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
                r'type="application/json">(.*?)</script>',
                response.text,
                flags=re.DOTALL,
            )
            if not match:
                return str(uid or "")
            document = json.loads(match.group(1))
            user = (
                document.get("__DEFAULT_SCOPE__", {})
                .get("webapp.user-detail", {})
                .get("userInfo", {})
                .get("user", {})
            )
            return str(user.get("secUid") or uid or "")
        except Exception:
            return str(uid or "")

    def fetch_videos(self, uid, mode, count=30, cursor=0, sec_uid=""):
        """Fetch only the selected likes/reposts list; never fall back to all videos."""
        if self._closed or mode not in {"likes", "reposts"}:
            return {"ids": [], "cursor": cursor, "has_more": False, "error": "unavailable"}
        endpoint = "favorite" if mode == "likes" else "repost"
        params = {
            "aid": "1988",
            "count": max(1, min(int(count), 30)),
            "cursor": max(0, int(cursor)),
            "secUid": str(sec_uid or uid or ""),
        }
        if uid:
            params["user_id"] = str(uid)
        last_response = None
        for include_user_id in (True, False):
            request_params = dict(params)
            if not include_user_id:
                request_params.pop("user_id", None)
            try:
                response = self.session.get(
                    f"{TIKTOK_BASE_URL}/api/{endpoint}/item_list/",
                    params=request_params,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                payload = self._response_json(response)
            except Exception:
                payload = None
            if not payload:
                continue
            last_response = payload
            code = payload.get("status_code", 0)
            if code not in (0, "0", None):
                continue
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            items = payload.get("itemList") or payload.get("aweme_list") or data.get("itemList") or []
            ids = []
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    video_id = str(item.get("id") or item.get("aweme_id") or "")
                    if re.fullmatch(r"\d{10,25}", video_id) and video_id not in ids:
                        ids.append(video_id)
            if ids:
                next_cursor = payload.get("cursor", cursor)
                try:
                    next_cursor = int(next_cursor)
                except (TypeError, ValueError):
                    next_cursor = cursor
                return {
                    "ids": ids[: max(1, min(int(count), 30))],
                    "cursor": next_cursor,
                    "has_more": self._as_bool(
                        payload.get("hasMore", payload.get("has_more", False))
                    ),
                    "error": "",
                }
            message = payload.get("status_msg") or payload.get("message") or ""
            if message and str(message).lower() not in {"success", "ok"}:
                continue
        return {
            "ids": [],
            "cursor": cursor,
            "has_more": False,
            "error": "list_unavailable" if last_response else "request_failed",
        }

    def remove_video(self, video_id, mode):
        """Remove one like/repost; fail closed on unknown or non-JSON responses."""
        video_id = str(video_id or "")
        if (
            self._closed
            or mode not in {"likes", "reposts"}
            or not re.fullmatch(r"\d{10,25}", video_id)
        ):
            return False, "invalid_request"
        if mode == "likes":
            path = "/api/commit/item/digg/"
            params = {"aid": "1988", "aweme_id": video_id, "type": "0"}
            payload = {"aweme_id": video_id, "type": "0", "aid": "1988"}
        else:
            path = "/api/repost/delete/"
            params = {"aid": "1988", "item_id": video_id}
            payload = {"item_id": video_id, "aweme_id": video_id, "aid": "1988"}
        try:
            LOGGER.info("tiktok_action stage=attempt action=%s", mode)
            response = self.session.post(
                f"{TIKTOK_BASE_URL}{path}",
                params=params,
                data=payload,
                timeout=10,
            )
        except requests.Timeout:
            LOGGER.warning("tiktok_action stage=transport_failure action=%s reason=timeout", mode)
            return False, "timeout"
        except requests.RequestException:
            LOGGER.warning("tiktok_action stage=transport_failure action=%s reason=network_error", mode)
            return False, "network_error"
        except Exception:
            LOGGER.warning("tiktok_action stage=transport_failure action=%s reason=request_failed", mode)
            return False, "request_failed"

        try:
            http_status = int(getattr(response, "status_code", 0))
        except (TypeError, ValueError):
            return False, "request_failed"
        if not 100 <= http_status <= 599:
            return False, "request_failed"
        LOGGER.info("tiktok_action stage=response action=%s http_status=%s", mode, http_status)
        if http_status != 200:
            return False, f"http_{http_status}"

        result = self._response_json(response)
        if not result:
            return False, "invalid_response"
        code = result.get("status_code")
        message = str(result.get("message") or result.get("status_msg") or "").lower()
        has_success_signal = (
            ("status_code" in result and code in (0, "0"))
            or message in {"success", "ok"}
        )
        if has_success_signal and code in (0, "0", None) and message in ("", "success", "ok"):
            LOGGER.info("tiktok_action stage=accepted action=%s", mode)
            return True, ""
        if code not in (0, "0", None):
            code_text = str(code)
            if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8:
                LOGGER.warning("tiktok_action stage=rejected action=%s api_code=%s", mode, code_text)
                return False, f"api_code_{code_text}"
        LOGGER.warning("tiktok_action stage=rejected action=%s reason=rejected", mode)
        return False, "rejected"

    def fetch_following(self, uid, sec_uid="", count=30, cursor=0):
        """Fetch one page from the authenticated account's own following list."""
        if self._closed:
            return {"users": [], "cursor": cursor, "has_more": False, "error": "unavailable"}
        try:
            page_size = max(1, min(int(count), 30))
            current_cursor = max(0, int(cursor))
        except (TypeError, ValueError):
            return {"users": [], "cursor": cursor, "has_more": False, "error": "invalid_request"}
        params = {
            "aid": "1988",
            "count": page_size,
            "cursor": current_cursor,
            "secUid": str(sec_uid or uid or ""),
            "scene": "21",
        }
        try:
            response = self.session.get(
                f"{TIKTOK_BASE_URL}/api/user/list/",
                params=params,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.Timeout:
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=timeout")
            return {"users": [], "cursor": current_cursor, "has_more": False, "error": "timeout"}
        except requests.RequestException:
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=network_error")
            return {"users": [], "cursor": current_cursor, "has_more": False, "error": "network_error"}
        except Exception:
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=request_failed")
            return {"users": [], "cursor": current_cursor, "has_more": False, "error": "request_failed"}

        http_status = getattr(response, "status_code", 0)
        payload = self._response_json(response)
        if not payload:
            safe_status = int(http_status) if str(http_status).isdecimal() else 0
            LOGGER.warning(
                "tiktok_action stage=list_failure action=following http_status=%s reason=invalid_response",
                safe_status,
            )
            return {
                "users": [], "cursor": current_cursor, "has_more": False,
                "error": f"http_{safe_status}" if safe_status and safe_status != 200 else "invalid_response",
            }

        code = payload.get("statusCode", payload.get("status_code", 0))
        if code not in (0, "0", None):
            code_text = str(code)
            if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8:
                LOGGER.warning(
                    "tiktok_action stage=list_failure action=following api_code=%s", code_text
                )
                return {
                    "users": [], "cursor": current_cursor, "has_more": False,
                    "error": f"api_code_{code_text}",
                }
            return {"users": [], "cursor": current_cursor, "has_more": False, "error": "list_unavailable"}

        raw_users = payload.get("userList") or payload.get("users") or []
        if not isinstance(raw_users, list):
            raw_users = []
        users = []
        seen = set()
        for item in raw_users:
            if not isinstance(item, dict):
                continue
            user = item.get("user") if isinstance(item.get("user"), dict) else item
            user_id = str(user.get("id") or user.get("uid") or user.get("user_id") or "")
            user_sec_uid = str(user.get("secUid") or user.get("sec_uid") or "")
            username = str(
                user.get("uniqueId") or user.get("unique_id") or user.get("username") or ""
            ).strip().lstrip("@")
            name = str(user.get("nickname") or user.get("name") or username).strip()
            key = user_sec_uid or user_id or username.casefold()
            if not key or key in seen or not username or not (user_id or user_sec_uid):
                continue
            seen.add(key)
            users.append({
                "user_id": user_id,
                "sec_uid": user_sec_uid,
                "username": username,
                "name": name or username,
            })
        next_cursor = payload.get("minCursor", payload.get("cursor", current_cursor))
        try:
            next_cursor = int(next_cursor)
        except (TypeError, ValueError):
            next_cursor = current_cursor
        has_more = self._as_bool(payload.get("hasMore", payload.get("has_more", False)))
        if has_more and next_cursor == current_cursor:
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=cursor_stalled")
            has_more = False
        LOGGER.info(
            "tiktok_action stage=list_response action=following count=%s has_more=%s",
            len(users),
            int(has_more),
        )
        return {"users": users[:page_size], "cursor": next_cursor, "has_more": has_more, "error": ""}

    def unfollow_user(self, user):
        """Request one selected unfollow; callers must obtain explicit user confirmation first."""
        if self._closed or not isinstance(user, dict):
            return False, "invalid_request"
        user_id = str(user.get("user_id") or user.get("id") or user.get("uid") or "")
        sec_uid = str(user.get("sec_uid") or user.get("secUid") or "")
        if not user_id and not sec_uid:
            return False, "invalid_request"
        params = {"aid": "1988", "type": "0"}
        payload = {"aid": "1988", "type": "0"}
        if sec_uid:
            params["sec_user_id"] = sec_uid
            payload["sec_user_id"] = sec_uid
        if user_id:
            params["user_id"] = user_id
            payload["user_id"] = user_id
        try:
            LOGGER.info("tiktok_action stage=attempt action=unfollow")
            response = self.session.post(
                f"{TIKTOK_BASE_URL}/api/commit/follow/user/",
                params=params,
                data=payload,
                timeout=10,
            )
        except requests.Timeout:
            LOGGER.warning("tiktok_action stage=transport_failure action=unfollow reason=timeout")
            return False, "timeout"
        except requests.RequestException:
            LOGGER.warning("tiktok_action stage=transport_failure action=unfollow reason=network_error")
            return False, "network_error"
        except Exception:
            LOGGER.warning("tiktok_action stage=transport_failure action=unfollow reason=request_failed")
            return False, "request_failed"

        try:
            http_status = int(getattr(response, "status_code", 0))
        except (TypeError, ValueError):
            return False, "request_failed"
        LOGGER.info("tiktok_action stage=response action=unfollow http_status=%s", http_status)
        if http_status != 200:
            return False, f"http_{http_status}"
        result = self._response_json(response)
        if not result:
            return False, "invalid_response"
        code = result.get("status_code", result.get("statusCode"))
        message = str(result.get("message") or result.get("status_msg") or "").lower()
        explicit_success = message in {"success", "ok"} or result.get("success") is True
        explicit_rejection = bool(message) and message not in {"success", "ok"}
        if code in (0, "0", None) and explicit_success and not explicit_rejection:
            LOGGER.info("tiktok_action stage=accepted action=unfollow")
            return True, ""
        if code in (0, "0", None) and explicit_rejection:
            LOGGER.warning("tiktok_action stage=rejected action=unfollow reason=rejected")
            return False, "rejected"
        if code in (0, "0", None) and not explicit_success:
            LOGGER.warning("tiktok_action stage=rejected action=unfollow reason=unverified")
            return False, "unverified"
        if code not in (0, "0", None):
            code_text = str(code)
            if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8:
                LOGGER.warning("tiktok_action stage=rejected action=unfollow api_code=%s", code_text)
                return False, f"api_code_{code_text}"
        LOGGER.warning("tiktok_action stage=rejected action=unfollow reason=rejected")
        return False, "rejected"
