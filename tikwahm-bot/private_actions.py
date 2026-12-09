"""Short-lived TikTok account actions used by the private section of TikWahm.

Credentials are held only by the in-memory requests.Session owned by the bot
process. This module never persists, prints, or returns raw cookie values.
"""

import json
import logging
import re
from urllib.parse import quote, urlparse

import requests


LOGGER = logging.getLogger(__name__)
TIKTOK_BASE_URL = "https://www.tiktok.com"
REQUEST_TIMEOUT_SECONDS = 15
MAX_VIDEO_ID_LENGTH = 25
TIKTOK_THUMBNAIL_HOST_SUFFIXES = (
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "tiktokcdn-eu.com",
    "tiktokcdn-in.com",
    "tiktokv.com",
    "tiktokv.us",
    "ibytedtos.com",
    "byteoversea.com",
)
ALLOWED_COOKIE_NAMES = frozenset(
    {
        "cmpl_token",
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
        "g_state",
        "last_login_method",
        "multi_sids",
        "perf_feed_cache",
        "s_v_web_id",
        "store-country-code",
        "store-country-code-src",
        "store-country-sign",
        "store-idc",
        "tiktok_webapp_theme",
        "tiktok_webapp_theme_source",
        "tt-target-idc",
        "tt-target-idc-sign",
        "tt_session_tlb_tag",
    }
)


COOKIE_NAME_MAP = {name.casefold(): name for name in ALLOWED_COOKIE_NAMES}
COOKIE_NAME_MAP["session_key"] = "sessionid"


def _canonical_cookie_name(name):
    if not isinstance(name, str):
        return ""
    clean_name = name.strip()
    canonical_name = COOKIE_NAME_MAP.get(clean_name.casefold())
    if canonical_name:
        return canonical_name
    if re.fullmatch(
        r"passport-sotl-auth-token-nonce_[A-Za-z0-9_-]{1,128}",
        clean_name,
        flags=re.IGNORECASE,
    ):
        return clean_name
    return ""


def _safe_cookie_value(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > 16_384 or any(ch in value for ch in "\r\n;"):
        return ""
    return value


def _first_account_text(containers, names):
    for container in containers:
        if not isinstance(container, dict):
            continue
        for name in names:
            value = container.get(name)
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                continue
            text = str(value).strip()
            if (
                text
                and len(text) <= 256
                and not any(ord(char) < 32 or ord(char) == 127 for char in text)
            ):
                return text
    return ""


def _valid_sec_uid(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ""
    text = str(value).strip()
    if (
        len(text) < 8
        or len(text) > 256
        or text.isdecimal()
        or not re.fullmatch(r"[A-Za-z0-9_-]+", text)
    ):
        return ""
    return text


def _iter_url_candidates(value):
    if isinstance(value, str):
        candidate = value.strip()
        if candidate:
            yield candidate
        return
    if isinstance(value, dict):
        for key in ("url_list", "urlList", "urls", "url"):
            yield from _iter_url_candidates(value.get(key))
    elif isinstance(value, list):
        for candidate in value:
            yield from _iter_url_candidates(candidate)


def _first_url(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("url_list", "urlList", "urls", "url"):
            candidate = _first_url(value.get(key))
            if candidate:
                return candidate
    if isinstance(value, list):
        for candidate_value in value:
            candidate = _first_url(candidate_value)
            if candidate:
                return candidate
    return ""


def _safe_thumbnail_url(value):
    for candidate in _iter_url_candidates(value):
        try:
            parsed = urlparse(candidate)
            host = (parsed.hostname or "").casefold()
            has_port = parsed.port is not None
        except Exception:
            continue
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username
            or parsed.password
            or has_port
            or parsed.fragment
            or not any(
                host == suffix or host.endswith("." + suffix)
                for suffix in TIKTOK_THUMBNAIL_HOST_SUFFIXES
            )
        ):
            continue
        return candidate
    return ""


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
            if _canonical_cookie_name(name) and _safe_cookie_value(value):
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

    def get_account_info(self):
        """Verify a session and return only TikTok-provided account fields."""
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
            response_code = payload.get("status_code")
            if response_code is None:
                response_code = payload.get("statusCode")
            success = payload.get("message") == "success" or response_code in (0, "0")
            if not success:
                continue
            containers = [data]
            for key in ("user", "account", "user_info", "account_info"):
                nested = data.get(key)
                if isinstance(nested, dict):
                    containers.append(nested)
            user_id = _first_account_text(
                containers, ("user_id_str", "user_id", "uid", "id")
            )
            username = _first_account_text(
                containers, ("username", "unique_id", "uniqueId")
            ).lstrip("@")
            if username and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", username):
                username = ""
            if not user_id and not username:
                continue
            display_name = _first_account_text(
                containers, ("screen_name", "name", "nickname", "display_name")
            ) or username
            profile_user = {}
            profile_stats = {}
            if username and not self._closed:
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
                            user_info = (
                                document.get("__DEFAULT_SCOPE__", {})
                                .get("webapp.user-detail", {})
                                .get("userInfo", {})
                            )
                            if isinstance(user_info, dict):
                                candidate_user = user_info.get("user")
                                candidate_stats = user_info.get("stats")
                                if isinstance(candidate_user, dict):
                                    profile_user = candidate_user
                                if isinstance(candidate_stats, dict):
                                    profile_stats = candidate_stats
                except Exception:
                    pass
            profile_containers = containers + [profile_user, profile_stats]
            profile_name = _first_account_text(
                [profile_user], ("nickname", "display_name", "screen_name", "name")
            )
            if profile_name and (not display_name or display_name.lower().startswith("user")):
                display_name = profile_name
            info = {
                "valid": True,
                "uid": user_id or "",
                "username": username,
                "name": display_name or username,
            }
            sec_uid = _valid_sec_uid(
                _first_account_text(profile_containers, ("secUid", "sec_uid", "secuid"))
            )
            if sec_uid:
                info["sec_uid"] = sec_uid
            bio = _first_account_text(
                [profile_user], ("signature", "bioDescription", "bio", "description")
            )
            if bio:
                info["bio"] = bio[:500]
            for output_key, aliases in (
                ("followers", ("followerCount", "follower_count", "followers")),
                ("following", ("followingCount", "following_count", "following")),
                ("likes", ("heartCount", "heart_count", "likes")),
                ("videos", ("videoCount", "video_count", "videos")),
            ):
                value = _first_account_text([profile_stats], aliases)
                if value:
                    info[output_key] = value
            if isinstance(profile_user.get("verified"), bool):
                info["verified"] = profile_user["verified"]
            email = _first_account_text(
                profile_containers, ("email", "email_address", "emailAddress")
            )
            phone = _first_account_text(
                profile_containers,
                ("mobile", "phone", "phone_number", "phoneNumber"),
            )
            if email:
                info["email"] = email
            if phone:
                info["phone"] = phone
            return info
        return {"valid": False}

    def get_sec_uid(self, uid, username=""):
        supplied = _valid_sec_uid(uid)
        if supplied:
            return supplied
        clean_user = str(username or "").strip().lstrip("@")
        if not clean_user or self._closed:
            return ""
        try:
            response = self.session.get(
                f"{TIKTOK_BASE_URL}/@{quote(clean_user, safe='._-')}",
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code != 200:
                return ""
            match = re.search(
                r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
                r'type="application/json">(.*?)</script>',
                response.text,
                flags=re.DOTALL,
            )
            if not match:
                return ""
            document = json.loads(match.group(1))
            user = (
                document.get("__DEFAULT_SCOPE__", {})
                .get("webapp.user-detail", {})
                .get("userInfo", {})
                .get("user", {})
            )
            return _valid_sec_uid(user.get("secUid") or user.get("sec_uid") or "")
        except Exception:
            return ""

    def fetch_videos(self, uid, mode, count=30, cursor=0, sec_uid=""):
        """Fetch one page of likes/reposts, preserving safe IDs and thumbnail metadata."""
        if self._closed or mode not in {"likes", "reposts"}:
            return {
                "ids": [], "videos": [], "cursor": cursor,
                "has_more": False, "error": "unavailable",
            }
        if isinstance(count, bool) or isinstance(cursor, bool):
            return {
                "ids": [], "videos": [], "cursor": 0,
                "has_more": False, "error": "invalid_request",
            }
        try:
            count_value = max(1, min(int(count), 30))
            cursor_number = max(0, int(cursor))
        except (TypeError, ValueError, OverflowError):
            return {
                "ids": [], "videos": [], "cursor": 0,
                "has_more": False, "error": "invalid_request",
            }
        endpoint = "favorite" if mode == "likes" else "repost"
        params = {
            "aid": "1988",
            "count": count_value,
            "cursor": cursor_number,
        }
        valid_sec_uid = _valid_sec_uid(sec_uid)
        if valid_sec_uid and valid_sec_uid != str(uid or ""):
            params["secUid"] = valid_sec_uid
        if uid:
            params["user_id"] = str(uid)
        last_error = "request_failed"
        for attempt, include_user_id in enumerate((True, False), start=1):
            request_params = dict(params)
            if not include_user_id:
                request_params.pop("user_id", None)
            try:
                response = self.session.get(
                    f"{TIKTOK_BASE_URL}/api/{endpoint}/item_list/",
                    params=request_params,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except requests.Timeout:
                last_error = "timeout"
                LOGGER.warning(
                    "TikTok repost-list GET failed (attempt=%d, reason=timeout)",
                    attempt,
                )
                continue
            except requests.RequestException as exc:
                last_error = "network_error"
                LOGGER.warning(
                    "TikTok repost-list GET failed (attempt=%d, reason=network_error, exception_type=%s)",
                    attempt,
                    type(exc).__name__,
                )
                continue
            except Exception as exc:
                last_error = "request_failed"
                LOGGER.warning(
                    "TikTok repost-list GET failed (attempt=%d, reason=request_failed, exception_type=%s)",
                    attempt,
                    type(exc).__name__,
                )
                continue

            try:
                http_status = int(getattr(response, "status_code", 0))
            except (TypeError, ValueError):
                http_status = 0
            headers = getattr(response, "headers", {})
            try:
                raw_content_type = headers.get("Content-Type", "")
            except Exception:
                raw_content_type = ""
            content_kind = (
                "json" if "json" in str(raw_content_type).casefold()
                else "non_json" if raw_content_type
                else "unknown"
            )
            if http_status != 200:
                last_error = (
                    f"http_{http_status}"
                    if 100 <= http_status <= 599
                    else "request_failed"
                )
                LOGGER.warning(
                    "TikTok repost-list GET response (attempt=%d, http=%s, content_type=%s)",
                    attempt,
                    http_status if 100 <= http_status <= 599 else "invalid",
                    content_kind,
                )
                continue

            try:
                decoded_payload = response.json()
            except Exception as exc:
                last_error = "invalid_response"
                LOGGER.warning(
                    "TikTok repost-list GET JSON decode failed (attempt=%d, json_decode_exception_type=%s)",
                    attempt,
                    type(exc).__name__,
                )
                continue
            root_type = (
                "dict" if isinstance(decoded_payload, dict)
                else "list" if isinstance(decoded_payload, list)
                else "other"
            )
            LOGGER.info(
                "TikTok repost-list GET JSON root (attempt=%d, json_root_type=%s)",
                attempt,
                root_type,
            )
            if not isinstance(decoded_payload, dict):
                last_error = "invalid_response"
                continue
            payload = decoded_payload
            code = payload.get("status_code")
            if (isinstance(code, int) and not isinstance(code, bool) and code == 0) or code == "0":
                safe_code = "0"
            elif isinstance(code, int) and not isinstance(code, bool) and 0 <= code <= 99_999_999:
                safe_code = str(code)
            elif isinstance(code, str) and code.isascii() and code.isdecimal() and len(code) <= 8:
                safe_code = code
            else:
                safe_code = "missing" if code is None else "other"
            data = payload.get("data")
            shape = [
                f"top.{key}"
                for key in ("status_code", "status_msg", "cursor", "hasMore", "has_more", "data")
                if key in payload
            ]
            list_keys = ("itemList", "aweme_list", "item_list", "items")
            list_lengths = []
            for key in list_keys:
                if isinstance(payload.get(key), list):
                    shape.append(f"top.{key}")
                    list_lengths.append(len(payload[key]))
            if isinstance(data, dict):
                for key in list_keys:
                    if isinstance(data.get(key), list):
                        shape.append(f"data.{key}")
                        list_lengths.append(len(data[key]))
            elif isinstance(data, list):
                shape.append("data:list")
                list_lengths.append(len(data))
            LOGGER.info(
                "TikTok repost-list GET response (attempt=%d, http=200, content_type=%s, api_code=%s, shape=%s, list_count=%s)",
                attempt,
                content_kind,
                safe_code,
                ",".join(shape) if shape else "none",
                max(list_lengths) if list_lengths else "none",
            )
            message = str(payload.get("status_msg") or payload.get("message") or "").lower()
            if code not in (0, "0", None) and message not in {"success", "ok"}:
                code_text = str(code)
                last_error = (
                    f"api_code_{code_text}"
                    if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8
                    else "list_unavailable"
                )
                continue

            containers = [payload]
            if isinstance(data, dict):
                containers.append(data)
            item_list = next(
                (
                    candidate
                    for container in containers
                    for key in list_keys
                    if isinstance((candidate := container.get(key)), list)
                    and candidate
                ),
                None,
            )
            if item_list is None:
                item_list = next(
                    (
                        candidate
                        for container in containers
                        for key in list_keys
                        if isinstance((candidate := container.get(key)), list)
                    ),
                    None,
                )
            if item_list is None and isinstance(data, list):
                item_list = data
            if item_list is None:
                last_error = "list_unavailable"
                continue

            videos = []
            seen_ids = set()
            for item in item_list:
                if not isinstance(item, dict):
                    continue
                video_id = str(
                    item.get("id") or item.get("aweme_id") or item.get("awemeId") or ""
                )
                if not re.fullmatch(rf"\d{{10,{MAX_VIDEO_ID_LENGTH}}}", video_id):
                    continue
                if video_id in seen_ids:
                    continue
                seen_ids.add(video_id)
                video_meta = item.get("video") if isinstance(item.get("video"), dict) else {}
                cover = (
                    video_meta.get("cover")
                    or video_meta.get("origin_cover")
                    or video_meta.get("dynamic_cover")
                    or item.get("cover")
                )
                videos.append(
                    {
                        "id": video_id,
                        "description": _first_account_text(
                            [item], ("desc", "description")
                        )[:500],
                        "cover_url": _safe_thumbnail_url(cover),
                    }
                )

            api_cursor_value = payload.get("cursor")
            if api_cursor_value is None and isinstance(data, dict):
                api_cursor_value = data.get("cursor")
            try:
                next_cursor = (
                    int(api_cursor_value)
                    if api_cursor_value is not None
                    else cursor_number
                )
            except (TypeError, ValueError):
                next_cursor = cursor_number
            has_more_value = payload.get("hasMore", payload.get("has_more"))
            if has_more_value is None and isinstance(data, dict):
                has_more_value = data.get("hasMore", data.get("has_more"))
            has_more = str(has_more_value).strip().lower() not in {
                "", "0", "false", "no", "none", "null"
            }
            return {
                "ids": [video["id"] for video in videos[:count_value]],
                "videos": videos[:count_value],
                "cursor": next_cursor,
                "has_more": has_more,
                "error": "",
            }
        return {
            "ids": [],
            "videos": [],
            "cursor": cursor,
            "has_more": False,
            "error": last_error,
        }

    def fetch_following(self, uid, sec_uid="", count=30, cursor=0):
        """Fetch one page from the authenticated account's own following list."""
        if self._closed:
            return {"users": [], "cursor": cursor, "has_more": False, "error": "unavailable"}
        if isinstance(count, bool) or isinstance(cursor, bool):
            return {"users": [], "cursor": 0, "has_more": False, "error": "invalid_request"}
        try:
            page_size = max(1, min(int(count), 30))
            current_cursor = max(0, int(cursor))
        except (TypeError, ValueError, OverflowError):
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

        payload = self._response_json(response)
        if not payload:
            try:
                status = int(getattr(response, "status_code", 0))
            except (TypeError, ValueError):
                status = 0
            error = f"http_{status}" if status and status != 200 else "invalid_response"
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=invalid_response")
            return {"users": [], "cursor": current_cursor, "has_more": False, "error": error}

        code = payload.get("statusCode", payload.get("status_code", 0))
        if code not in (0, "0", None):
            code_text = str(code)
            error = f"api_code_{code_text}" if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8 else "list_unavailable"
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=api_error")
            return {"users": [], "cursor": current_cursor, "has_more": False, "error": error}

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
            username = str(user.get("uniqueId") or user.get("unique_id") or user.get("username") or "").strip().lstrip("@")
            name = str(user.get("nickname") or user.get("name") or username).strip()
            key = user_sec_uid or user_id or username.casefold()
            if not key or key in seen or not username or not (user_id or user_sec_uid):
                continue
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", username):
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
        except (TypeError, ValueError, OverflowError):
            next_cursor = current_cursor
        has_more_value = payload.get("hasMore", payload.get("has_more", False))
        has_more = str(has_more_value).strip().lower() not in {"", "0", "false", "no", "none", "null"}
        if has_more and next_cursor == current_cursor:
            LOGGER.warning("tiktok_action stage=list_failure action=following reason=cursor_stalled")
            has_more = False
        return {"users": users[:page_size], "cursor": next_cursor, "has_more": has_more, "error": ""}

    def unfollow_user(self, user):
        """Request one selected unfollow; callers must obtain explicit user confirmation first."""
        if self._closed or not isinstance(user, dict):
            return False, "invalid_request"
        user_id = str(user.get("user_id") or user.get("id") or user.get("uid") or "")
        raw_sec_uid = str(user.get("sec_uid") or user.get("secUid") or "")
        if user_id and not re.fullmatch(r"\d{1,32}", user_id):
            return False, "invalid_request"
        sec_uid = _valid_sec_uid(raw_sec_uid)
        if raw_sec_uid and not sec_uid:
            return False, "invalid_request"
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
        if code not in (0, "0", None):
            code_text = str(code)
            if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8:
                return False, f"api_code_{code_text}"
        LOGGER.warning("tiktok_action stage=rejected action=unfollow reason=unverified")
        return False, "rejected"

    def remove_video(self, video_id, mode):
        """Remove one like/repost; fail closed on unknown or non-JSON responses."""
        video_id = str(video_id or "")
        if (
            self._closed
            or mode not in {"likes", "reposts"}
            or not re.fullmatch(r"\d{10,25}", video_id)
        ):
            return False, "invalid_request"
        request_headers = None
        if mode == "likes":
            path = "/api/commit/item/digg/"
            params = {"aid": "1988", "aweme_id": video_id, "type": "0"}
            payload = {"aweme_id": video_id, "type": "0", "aid": "1988"}
        else:
            # Verified TikTok web request for deleting exactly one repost.
            path = "/tiktok/v1/upvote/delete"
            params = {"aid": "1988", "item_id": video_id}
            payload = ""
            request_headers = {
                "Content-Type": "application/x-www-form-urlencoded",
            }
        try:
            response = self.session.post(
                f"{TIKTOK_BASE_URL}{path}",
                **{
                    "params": params,
                    "timeout": 10,
                    **({"data": payload} if payload is not None else {}),
                    **({"headers": request_headers} if request_headers else {}),
                },
            )
        except requests.Timeout:
            return False, "timeout"
        except requests.RequestException:
            return False, "network_error"
        except Exception:
            return False, "request_failed"

        try:
            http_status = int(getattr(response, "status_code", 0))
        except (TypeError, ValueError):
            return False, "request_failed"
        if not 100 <= http_status <= 599:
            return False, "request_failed"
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
            return True, ""
        if code not in (0, "0", None):
            code_text = str(code)
            if code_text.isascii() and code_text.isdecimal() and len(code_text) <= 8:
                return False, f"api_code_{code_text}"
        return False, "rejected"
