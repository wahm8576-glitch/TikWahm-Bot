"""Internal helpers for public TikTok image-story retrieval.

Session cookies are provided at runtime by the caller and are never persisted or logged.
The module deliberately exposes no video playback/download path.
"""
import json
import socket
import urllib.error
import urllib.request
from io import BytesIO
from urllib.parse import urlencode, urlsplit

from PIL import Image

STORY_ENDPOINT = "https://www.tiktok.com/api/story/item_list"
MEDIA_HOST_SUFFIXES = (
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokcdn-in.com",
    "tiktokv.com", "tiktokv.us", "ibytedtos.com", "byteoversea.com",
)
DENIAL_MARKERS = (
    "captcha", "verify you are human", "checking your browser", "access denied",
    "unauthorized", "access restricted", "too many requests", "forbidden",
    "request blocked", "unusual traffic", "security challenge", "robot check",
)
BLOCKED_HTTP_STATUSES = {401, 403, 412, 418, 429, 451}
MAX_STORY_RESPONSE_BYTES = 1_000_000
MAX_IMAGE_BYTES = 10 * 1024 * 1024


class TikTokStoryError(Exception):
    """An expected story retrieval or media validation failure."""


class TikTokStoryAccessBlocked(TikTokStoryError):
    """TikTok or its media host denied the request or presented a challenge."""


class TikTokStoryRetryable(TikTokStoryError):
    """A genuine proxy/network connection failure or timeout."""


class _StoryAPIRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        try:
            parsed = urlsplit(new_url)
            host = (parsed.hostname or "").lower().rstrip(".")
        except ValueError as exc:
            raise TikTokStoryAccessBlocked("Untrusted story API redirect") from exc
        if parsed.scheme.lower() != "https" or host not in {
            "www.tiktok.com", "tiktok.com", "m.tiktok.com"
        }:
            raise TikTokStoryAccessBlocked("Untrusted story API redirect")
        return super().redirect_request(request, file_pointer, code, message, headers, new_url)


class _StoryRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        try:
            parsed = urlsplit(new_url)
            host = (parsed.hostname or "").lower().rstrip(".")
        except ValueError as exc:
            raise TikTokStoryAccessBlocked("Untrusted story media redirect") from exc
        if parsed.scheme.lower() != "https" or not any(
            host == domain or host.endswith("." + domain)
            for domain in MEDIA_HOST_SUFFIXES
        ):
            raise TikTokStoryAccessBlocked("Untrusted story media redirect")
        return super().redirect_request(request, file_pointer, code, message, headers, new_url)


def _proxy_url(proxy):
    from urllib.parse import quote

    return (
        f"http://{quote(str(proxy['username']), safe='')}:{quote(str(proxy['password']), safe='')}"
        f"@{proxy['host']}:{proxy['port']}"
    )


def _proxy_opener(proxy, extra_handlers=()):
    if not isinstance(proxy, dict):
        raise TikTokStoryError("No configured proxy is available")
    proxy_url = _proxy_url(proxy)
    return urllib.request.build_opener(
        *extra_handlers,
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}),
    )


def _is_connection_failure(exc):
    return isinstance(exc, (socket.timeout, TimeoutError, ConnectionError, socket.gaierror))


def _raise_transport_error(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if _is_connection_failure(reason):
        raise TikTokStoryRetryable("Story request could not connect") from exc
    raise TikTokStoryError("Story request failed") from exc


def _is_denial_text(value):
    text = str(value or "").casefold()
    return any(marker in text for marker in DENIAL_MARKERS)


def _handle_http_error(exc):
    status = int(getattr(exc, "code", 0) or 0)
    try:
        body = exc.read(4096).decode("utf-8", errors="ignore")
    except Exception:
        body = ""
    finally:
        try:
            exc.close()
        except Exception:
            pass
    if status in BLOCKED_HTTP_STATUSES or _is_denial_text(body):
        raise TikTokStoryAccessBlocked("TikTok refused the story request") from exc
    raise TikTokStoryError("TikTok story request returned an error") from exc


def request_story_payload(sec_uid, username, session_cookie, proxy, timeout=20):
    """Fetch one story page with a server-side session cookie and one selected proxy."""
    cookie = str(session_cookie or "").strip()
    sec_uid = str(sec_uid or "").strip()
    username = str(username or "").strip().lstrip("@")
    if not cookie or "\r" in cookie or "\n" in cookie:
        raise TikTokStoryError("Story session is not configured")
    if not sec_uid or "\r" in sec_uid or "\n" in sec_uid:
        raise TikTokStoryError("Public account identifier is unavailable")
    if not username or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._" for char in username):
        raise TikTokStoryError("Invalid public account name")

    endpoint = STORY_ENDPOINT + "?" + urlencode({"secUid": sec_uid, "count": 30, "cursor": 0})
    request = urllib.request.Request(
        endpoint,
        headers={
            "Accept": "application/json, text/plain, */*",
            "Cache-Control": "no-cache",
            "Cookie": cookie,
            "Referer": f"https://www.tiktok.com/@{username}",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        },
    )
    try:
        with _proxy_opener(proxy, (_StoryAPIRedirectHandler(),)).open(
            request, timeout=timeout
        ) as response:
            status = response.getcode()
            content_type = response.headers.get_content_type()
            raw = response.read(MAX_STORY_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        _handle_http_error(exc)
    except urllib.error.URLError as exc:
        _raise_transport_error(exc)
    except (socket.timeout, TimeoutError, ConnectionError) as exc:
        raise TikTokStoryRetryable("Story request could not connect") from exc
    except OSError as exc:
        _raise_transport_error(exc)

    if status in BLOCKED_HTTP_STATUSES:
        raise TikTokStoryAccessBlocked("TikTok refused the story request")
    if not isinstance(status, int) or status < 200 or status >= 300:
        raise TikTokStoryError("TikTok story request returned an error")
    if len(raw) > MAX_STORY_RESPONSE_BYTES:
        raise TikTokStoryError("TikTok story response exceeded the size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if content_type == "text/html" or _is_denial_text(raw[:4096].decode("utf-8", errors="ignore")):
            raise TikTokStoryAccessBlocked("TikTok returned a challenge page") from exc
        raise TikTokStoryError("TikTok returned an invalid story response") from exc
    if not isinstance(payload, dict):
        raise TikTokStoryError("TikTok returned an invalid story response")

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    status_code = data.get("status_code", data.get("statusCode", payload.get("status_code")))
    status_message = data.get(
        "status_msg", data.get("statusMsg", payload.get("status_msg", payload.get("message", "")))
    )
    if _is_denial_text(status_message) or str(status_code).strip() in {"401", "403", "429"}:
        raise TikTokStoryAccessBlocked("TikTok refused the story request")
    if status_code not in (None, 0, "0"):
        raise TikTokStoryError("TikTok did not return story data")
    return payload


_IMAGE_CONTAINER_KEYS = {
    "imagepost", "image_post", "images", "imagelist", "image_list", "imageurls",
    "image_urls", "imageinfo", "image_info", "image", "imageurl", "image_url",
    "displayimage", "display_image", "storyimage", "story_image", "photo",
}
_URL_LIST_KEYS = {"urllist", "url_list", "url_list_v2", "urlList"}
_DIRECT_URL_KEYS = {"url", "uri"}


def _trusted_media_url(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme.lower() != "https" or parsed.username or parsed.password or parsed.port:
            return False
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in MEDIA_HOST_SUFFIXES)


def _collect_image_urls(node, depth=0):
    if depth > 10:
        return []
    if isinstance(node, str):
        return [node] if _trusted_media_url(node) else []
    if isinstance(node, list):
        urls = []
        for item in node:
            urls.extend(_collect_image_urls(item, depth + 1))
        return urls
    if not isinstance(node, dict):
        return []

    urls = []
    for key, value in node.items():
        normalized = str(key).replace("-", "_").casefold()
        if normalized in _URL_LIST_KEYS and isinstance(value, list):
            # urlList contains alternate mirrors for one image; keep one, never duplicate it.
            first = next((url for url in value if _trusted_media_url(url)), None)
            if first:
                urls.append(first)
        elif normalized in _DIRECT_URL_KEYS and _trusted_media_url(value):
            urls.append(value)
        elif normalized in _IMAGE_CONTAINER_KEYS:
            urls.extend(_collect_image_urls(value, depth + 1))
    return urls


def extract_story_image_urls(payload, limit=35):
    """Return trusted image URLs from image-story structures only, preserving order."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    items = data.get("itemList", data.get("item_list", data.get("items", [])))
    if not isinstance(items, list):
        return []
    result = []
    seen = set()
    explicit_keys = {"imagepost", "image_post", "images", "imagelist", "image_list", "imageurls", "image_urls", "imageinfo", "image_info", "image", "photo"}
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or item.get("media_type") or "").casefold()
        if item_type in {"video", "story_video"}:
            continue
        if any(key in item for key in ("video", "videoUrl", "video_url", "playAddr", "play_addr")):
            # Never infer an image story from a video thumbnail or playback object.
            if not any(str(key).replace("-", "_").casefold() in {"imagepost", "image_post"} for key in item):
                continue
        for key, value in item.items():
            if str(key).replace("-", "_").casefold() not in explicit_keys:
                continue
            for url in _collect_image_urls(value):
                if url not in seen:
                    seen.add(url)
                    result.append(url)
                    if len(result) >= limit:
                        return result
    return result


class _MediaRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        if not _trusted_media_url(new_url):
            raise TikTokStoryAccessBlocked("Untrusted story image redirect")
        return super().redirect_request(request, file_pointer, code, message, headers, new_url)


def download_story_image(media_url, proxy, timeout=45):
    """Download and validate one TikTok-hosted story image; no cookies are sent to the CDN."""
    if not _trusted_media_url(media_url):
        raise TikTokStoryError("Story image URL is not trusted")
    request = urllib.request.Request(
        media_url,
        headers={
            "Accept": "image/*,application/octet-stream",
            "Referer": "https://www.tiktok.com/",
            "User-Agent": "Mozilla/5.0",
        },
    )
    try:
        opener = _proxy_opener(proxy, (_MediaRedirectHandler(),))
        with opener.open(request, timeout=timeout) as response:
            content_type = response.headers.get_content_type()
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_IMAGE_BYTES:
                raise TikTokStoryError("Story image exceeded the size limit")
            if not content_type.startswith("image/") and content_type != "application/octet-stream":
                raise TikTokStoryError("Story source did not return an image")
            data = response.read(MAX_IMAGE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        _handle_http_error(exc)
    except urllib.error.URLError as exc:
        _raise_transport_error(exc)
    except (socket.timeout, TimeoutError, ConnectionError) as exc:
        raise TikTokStoryRetryable("Story image could not connect") from exc
    except (TikTokStoryError, TikTokStoryRetryable, TikTokStoryAccessBlocked):
        raise
    except OSError as exc:
        _raise_transport_error(exc)

    if len(data) > MAX_IMAGE_BYTES:
        raise TikTokStoryError("Story image exceeded the size limit")
    try:
        with Image.open(BytesIO(data)) as image:
            image_format = image.format
            image.verify()
    except Exception as exc:
        raise TikTokStoryError("Story image data was invalid") from exc
    if image_format not in {"JPEG", "PNG"}:
        raise TikTokStoryError("Story image format is not supported")
    return data, "jpg" if image_format == "JPEG" else "png"
