"""TikWahm read-only public-data API primitives and router.

API keys are short-lived signed credentials issued only through the bot's
private chat. The pilot is intentionally stateless: keys expire after one day;
production should replace this signer with a persisted, revocable key registry.
"""
from collections import OrderedDict, deque
from datetime import datetime, timezone
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from typing import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Query, Response, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from urllib.parse import urlsplit

API_KEY_TTL_SECONDS = 24 * 60 * 60
API_RATE_LIMIT = 10
API_RATE_WINDOW_SECONDS = 60
API_MAX_VIDEO_BYTES = 47 * 1024 * 1024
API_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9._]{1,24}$")
_API_RATE_BUCKETS = OrderedDict()
_API_RATE_LOCK = threading.Lock()
_API_KEY_HEADER = APIKeyHeader(
    name="X-API-Key", scheme_name="TikWahmApiKey", auto_error=False
)


def derive_signing_secret(bot_token: str) -> bytes:
    """Derive an API signer unique to this bot token without storing another secret."""
    return hmac.new(
        str(bot_token).encode("utf-8"),
        b"tikwahm-public-api-key-v1",
        hashlib.sha256,
    ).digest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _key_subject(user_id, signing_secret: bytes) -> str:
    return hmac.new(
        signing_secret,
        ("telegram-user:" + str(user_id)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]


def issue_api_key(user_id, signing_secret: bytes, now=None):
    """Return a one-day, user-bound API key and its Unix expiry time."""
    if user_id is None or not str(user_id).isdigit():
        raise ValueError("A numeric Telegram user ID is required")
    issued_at = int(time.time() if now is None else now)
    claims = {
        "sub": _key_subject(user_id, signing_secret),
        "iat": issued_at,
        "exp": issued_at + API_KEY_TTL_SECONDS,
        "jti": secrets.token_urlsafe(12),
    }
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    unsigned = "twk1." + payload
    signature = _b64url(hmac.new(signing_secret, unsigned.encode("ascii"), hashlib.sha256).digest())
    return unsigned + "." + signature, claims["exp"]


def verify_api_key(api_key, signing_secret: bytes, now=None):
    """Verify a signed key and return only the small set of validated claims."""
    try:
        if not isinstance(api_key, str) or len(api_key) > 512:
            return None
        version, payload, supplied_signature = api_key.split(".", 2)
        if version != "twk1" or not payload or not supplied_signature:
            return None
        unsigned = version + "." + payload
        expected_signature = _b64url(
            hmac.new(signing_secret, unsigned.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(supplied_signature, expected_signature):
            return None
        claims = json.loads(_unb64url(payload).decode("utf-8"))
        if not isinstance(claims, dict):
            return None
        issued_at = int(claims.get("iat", 0))
        expires_at = int(claims.get("exp", 0))
        current_time = int(time.time() if now is None else now)
        subject = claims.get("sub")
        token_id = claims.get("jti")
        if (
            not isinstance(subject, str)
            or not re.fullmatch(r"[a-f0-9]{32}", subject)
            or not isinstance(token_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", token_id)
            or issued_at > current_time + 60
            or expires_at <= current_time
            or expires_at <= issued_at
            or expires_at - issued_at > API_KEY_TTL_SECONDS
        ):
            return None
        return {"sub": subject, "iat": issued_at, "exp": expires_at, "jti": token_id}
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError, base64.binascii.Error):
        return None


def reset_rate_limits_for_tests():
    with _API_RATE_LOCK:
        _API_RATE_BUCKETS.clear()


def _consume_rate_limit(subject, now=None):
    current_time = time.monotonic() if now is None else float(now)
    with _API_RATE_LOCK:
        bucket = _API_RATE_BUCKETS.get(subject)
        if bucket is None:
            bucket = deque()
            _API_RATE_BUCKETS[subject] = bucket
        while bucket and current_time - bucket[0] >= API_RATE_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= API_RATE_LIMIT:
            retry_after = max(1, int(API_RATE_WINDOW_SECONDS - (current_time - bucket[0])))
            _API_RATE_BUCKETS.move_to_end(subject)
            return False, retry_after
        bucket.append(current_time)
        _API_RATE_BUCKETS.move_to_end(subject)
        while len(_API_RATE_BUCKETS) > 10_000:
            _API_RATE_BUCKETS.popitem(last=False)
        return True, 0


class APIUpstreamError(Exception):
    """Raised when a configured TikWahm public-data source is unavailable."""


class APIInputError(Exception):
    """Raised when a supplied value is not accepted by a public-data adapter."""


class VideoDownloadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)


def _normalize_public_account_query(query):
    candidate = str(query or "").strip()
    if candidate.startswith("@"):
        candidate = candidate[1:]
    if API_USERNAME_PATTERN.fullmatch(candidate):
        return candidate
    try:
        parsed = urlsplit(candidate)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or (parsed.hostname or "").lower().rstrip(".") not in {"tiktok.com", "www.tiktok.com"}
            or parsed.username or parsed.password or parsed.port
        ):
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/@([A-Za-z0-9._]{1,24})/?", parsed.path or "")
    return match.group(1) if match else None


def _is_strict_tiktok_video_url(url, validator):
    value = str(url or "").strip()
    if not validator or not value or any(char.isspace() for char in value):
        return False
    try:
        return bool(validator(value))
    except Exception:
        return False


def create_api_router(
    signing_secret: bytes,
    profile_lookup: Callable[[str], Awaitable[dict]],
    social_list_lookup: Callable[[str, str, int], Awaitable[dict]],
    video_download: Callable[[str], Awaitable[bytes]] | None = None,
    video_url_validator: Callable[[str], bool] | None = None,
    video_metadata_lookup: Callable[[str], Awaitable[dict]] | None = None,
):
    """Build the API router around existing, allowlisted TikWahm data adapters."""
    router = APIRouter(prefix="/api/v1", tags=["TikWahm public data"])

    async def authenticated_claims(api_key: str = Security(_API_KEY_HEADER)):
        claims = verify_api_key(api_key, signing_secret)
        if claims is None:
            raise HTTPException(
                status_code=401,
                detail="A valid, unexpired X-API-Key is required.",
                headers={"WWW-Authenticate": "APIKey"},
            )
        allowed, retry_after = _consume_rate_limit(claims["sub"])
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please retry after the indicated delay.",
                headers={"Retry-After": str(retry_after)},
            )
        return claims

    @router.get("/profile/{username}", summary="Read a public TikTok profile")
    async def get_profile(username: str, _claims=Depends(authenticated_claims)):
        normalized = username.strip().lstrip("@")
        if not API_USERNAME_PATTERN.fullmatch(normalized):
            raise HTTPException(status_code=400, detail="Invalid TikTok username.")
        return await _get_profile_response(normalized, profile_lookup)

    @router.get("/search/accounts", summary="Search for one public account")
    async def search_public_account(q: str = Query(..., min_length=1, max_length=2048), _claims=Depends(authenticated_claims)):
        normalized = _normalize_public_account_query(q)
        if not normalized:
            raise HTTPException(
                status_code=400,
                detail="Enter a TikTok username or a public TikTok profile URL.",
            )
        result = await _get_profile_response(normalized, profile_lookup)
        result["meta"]["search_type"] = "public username lookup"
        return result

    @router.get(
        "/profile/{username}/followers",
        summary="Read up to three public followers",
    )
    async def get_followers(
        username: str,
        limit: int = Query(default=3, ge=1, le=3),
        _claims=Depends(authenticated_claims),
    ):
        return await _get_social_response(username, "followers", limit, social_list_lookup)

    @router.get(
        "/profile/{username}/following",
        summary="Read up to three public followed accounts",
    )
    async def get_following(
        username: str,
        limit: int = Query(default=3, ge=1, le=3),
        _claims=Depends(authenticated_claims),
    ):
        return await _get_social_response(username, "following", limit, social_list_lookup)

    @router.post("/media/video/metadata", summary="Read public metadata for a TikTok video")
    async def get_public_video_metadata(payload: VideoDownloadRequest, _claims=Depends(authenticated_claims)):
        url = payload.url.strip()
        if not _is_strict_tiktok_video_url(url, video_url_validator):
            raise HTTPException(
                status_code=400,
                detail="Provide one supported public TikTok video URL.",
            )
        if video_metadata_lookup is None:
            raise HTTPException(status_code=501, detail="Video metadata is not enabled in this API deployment.")
        try:
            metadata = await video_metadata_lookup(url)
        except APIInputError:
            raise HTTPException(status_code=400, detail="Provide one supported public TikTok video URL.") from None
        except APIUpstreamError:
            raise HTTPException(status_code=503, detail="The public TikTok video source is temporarily unavailable.") from None
        if not isinstance(metadata, dict) or metadata.get("type") != "video":
            raise HTTPException(status_code=502, detail="The source returned no usable public video metadata.")
        title = metadata.get("title")
        if title is not None and not isinstance(title, str):
            raise HTTPException(status_code=502, detail="The source returned invalid public video metadata.")
        return {
            "data": {"type": "video", "title": title.strip()[:900] if title else None},
            "meta": {
                "api_version": "v1",
                "source": "TikWahm public video source",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "notice": "Only the public video type and title are returned; media URLs are not exposed.",
            },
        }

    @router.post("/media/video", summary="Download a public TikTok video", responses={200: {"content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}}})
    async def download_public_video(payload: VideoDownloadRequest, _claims=Depends(authenticated_claims)):
        url = payload.url.strip()
        if not _is_strict_tiktok_video_url(url, video_url_validator):
            raise HTTPException(
                status_code=400,
                detail="Provide one supported public TikTok video URL.",
            )
        if video_download is None:
            raise HTTPException(status_code=501, detail="Video downloads are not enabled in this API deployment.")
        try:
            content = await video_download(url)
        except APIInputError:
            raise HTTPException(status_code=400, detail="Provide one supported public TikTok video URL.") from None
        except APIUpstreamError:
            raise HTTPException(status_code=503, detail="The public TikTok video source is temporarily unavailable.") from None
        if not isinstance(content, (bytes, bytearray)) or len(content) < 12 or bytes(content)[4:8] != b"ftyp":
            raise HTTPException(status_code=502, detail="The source did not return a usable MP4 video.")
        if len(content) > API_MAX_VIDEO_BYTES:
            raise HTTPException(status_code=502, detail="The source returned a video larger than the supported limit.")
        return Response(
            content=bytes(content),
            media_type="video/mp4",
            headers={
                "Content-Disposition": 'attachment; filename="tikwahm-video.mp4"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router


async def _get_profile_response(username, profile_lookup):
    try:
        result = await profile_lookup(username)
    except APIUpstreamError:
        raise HTTPException(status_code=503, detail="Public profile source is temporarily unavailable.") from None
    if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
        raise HTTPException(status_code=502, detail="The upstream source returned no usable public profile.")
    return {
        "data": result["data"],
        "meta": {
            "api_version": "v1",
            "source": result.get("source", "TikWahm public-data adapter"),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "cache_hit": bool(result.get("cache_hit", False)),
            "notice": "Public, third-party source data may be incomplete or change without notice.",
        },
    }


async def _get_social_response(username, list_kind, limit, social_list_lookup):
    normalized = username.strip().lstrip("@")
    if not API_USERNAME_PATTERN.fullmatch(normalized):
        raise HTTPException(status_code=400, detail="Invalid TikTok username.")
    try:
        result = await social_list_lookup(normalized, list_kind, limit)
    except APIUpstreamError:
        raise HTTPException(status_code=503, detail="The public list is unavailable or not visible.") from None
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise HTTPException(status_code=502, detail="The upstream source returned no usable public list.")
    return {
        "data": result["data"],
        "meta": {
            "api_version": "v1",
            "source": result.get("source", "TikWahm public-data adapter"),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "cache_hit": bool(result.get("cache_hit", False)),
            "limit": limit,
            "notice": "Only public list entries are returned; private or hidden lists are not exposed.",
        },
    }


def api_docs_html():
    """Static bilingual documentation with examples in common programming languages."""
    return r'''<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TikWahm API — دليل المطور</title>
<style>
:root{color-scheme:dark;--bg:#0d1522;--card:#152237;--line:#30445f;--text:#e7edf7;--muted:#b6c4d8;--mint:#70e0c8;--blue:#9dbdff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.7 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:960px;margin:auto;padding:24px 16px 56px}header,section{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px;margin:14px 0}
h1,h2,h3{line-height:1.3}h1{color:var(--mint);font-size:1.8rem}h2{color:var(--blue);font-size:1.25rem;margin-top:0}p,li{color:var(--muted)}a{color:var(--mint)}code,pre{font-family:ui-monospace,SFMono-Regular,Consolas,monospace}code{color:#c2d5ff;overflow-wrap:anywhere}pre{direction:ltr;text-align:left;overflow:auto;background:#0a1019;border:1px solid var(--line);border-radius:10px;padding:14px;color:#d8e4f5;font-size:.88rem;white-space:pre-wrap}.en{direction:ltr;text-align:left;border-top:1px dashed var(--line);padding-top:14px;margin-top:20px}.badge{display:inline-block;padding:2px 9px;border-radius:999px;background:#203750;color:var(--mint);font-size:.82rem}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:12px}.card{background:#101b2a;border:1px solid var(--line);border-radius:12px;padding:14px}.warn{border-right:4px solid #e6b65c;padding:8px 12px;background:#282316;border-radius:6px}.en .warn{border-right:0;border-left:4px solid #e6b65c}
</style>
</head><body><main>
<header><span class="badge">BETA · v1</span><h1>واجهة TikWahm API</h1>
<p>مصدر موحّد لبيانات TikTok العامة التي يعرضها TikWahm. يتطلب كل طلب بيانات ترويسة <code>X-API-Key</code> صالحة.</p>
<div class="en"><h2>TikWahm API</h2><p>A simple source for public TikTok data currently available through TikWahm. Data endpoints require a valid <code>X-API-Key</code> header.</p></div></header>
<section><h2>البداية السريعة</h2>
<ol><li>افتح البوت في محادثة خاصة واضغط «خدمة API» ثم «إنشاء مفتاح API».</li><li>انسخ المفتاح واحفظه كمتغير بيئة باسم <code>TIKWAHM_API_KEY</code>، ولا تضعه داخل تطبيق عام أو مستودع Git.</li><li>أرسل طلب HTTPS إلى أحد المسارات أدناه. المفتاح صالح ٢٤ ساعة ويمكن إصدار آخر من البوت.</li></ol>
<p class="warn">المفتاح التجريبي موقّع وينتهي بعد ٢٤ ساعة. لا توجد في النسخة التجريبية آلية إلغاء فردي فوري؛ إذا تسرب المفتاح، لا تشاركه واستخدم مفتاحًا جديدًا، وتنتهي صلاحية القديم تلقائيًا. حد الطلبات: ١٠ طلبات في الدقيقة لكل مستخدم تيليجرام، مشتركة بين مفاتيحه.</p>
<div class="en"><h2>Quick start</h2><ol><li>Open the bot in a private chat, choose “API Service”, then “Generate API Key”.</li><li>Store it in the <code>TIKWAHM_API_KEY</code> environment variable. Never commit it or expose it in a public client.</li><li>Send HTTPS requests to one of the routes below. Keys expire after 24 hours and can be reissued in the bot.</li></ol><p class="warn">Pilot keys cannot be individually revoked immediately. If one leaks, issue a replacement and let the old key expire. Rate limit: 10 requests per minute per Telegram user, shared across that user's keys.</p></div></section>
<section><h2>المسارات المتاحة</h2><div class="grid">
<div class="card"><h3><code>GET /api/v1/profile/{username}</code></h3><p>حقول عامة محددة: الاسم، اسم المستخدم، أعداد المتابعين/المتابَعين/الإعجابات، معرّف الحساب العام، اللغة، نوع الحساب، وتواريخ المصدر.</p></div>
<div class="card"><h3><code>GET /api/v1/search/accounts?q=...</code></h3><p>ابحث عن حساب عام بكتابة اسم المستخدم أو رابط صفحة TikTok العامة.</p></div>
<div class="card"><h3><code>GET /api/v1/profile/{username}/followers?limit=3</code></h3><p>أول ٣ متابعين متاحين للعامة كحد أقصى.</p></div>
<div class="card"><h3><code>GET /api/v1/profile/{username}/following?limit=3</code></h3><p>أول ٣ حسابات ظاهرة في قائمة «يتابع» كحد أقصى.</p></div>
<div class="card"><h3><code>POST /api/v1/media/video/metadata</code></h3><p>يستقبل رابط فيديو عام ويعيد نوعه وعنوانه/وصفه فقط كـJSON؛ لا يكشف رابط CDN.</p></div>
<div class="card"><h3><code>POST /api/v1/media/video</code></h3><p>نزّل فيديو TikTok عام عبر تدفق التنزيل الموجود في البوت؛ استجابة MP4 حتى ٤٧ MiB.</p></div></div>
<p>بيانات المنشور المتاحة من المصدر حاليًا مقتصرة على النوع والعنوان؛ لا يوجد مسار لخلاصة المنشورات أو الريبوستات. الحسابات الخاصة، بيانات الأمان/الموقع، وأدوات إدارة الحساب غير مشمولة. تنزيل الصور والستوري غير متاح في النسخة الحالية. توثيق تفاعلي: <a href="/docs">/docs</a> · مخطط OpenAPI: <a href="/openapi.json">/openapi.json</a>.</p>
<div class="en"><h2>Available routes</h2><div class="grid"><div class="card"><h3><code>GET /api/v1/profile/{username}</code></h3><p>Allowlisted public fields: name, username, follower/following/like counts, public account ID, language, account type, and source timestamps.</p></div><div class="card"><h3><code>GET /api/v1/search/accounts?q=...</code></h3><p>Look up one public account by username or public TikTok profile URL.</p></div><div class="card"><h3><code>GET /api/v1/profile/{username}/followers?limit=3</code></h3><p>Up to the first three publicly available followers.</p></div><div class="card"><h3><code>GET /api/v1/profile/{username}/following?limit=3</code></h3><p>Up to the first three entries in the public following list.</p></div><div class="card"><h3><code>POST /api/v1/media/video/metadata</code></h3><p>Return only the public video type and title as JSON; no CDN media URL is exposed.</p></div><div class="card"><h3><code>POST /api/v1/media/video</code></h3><p>Download a public TikTok video through the bot's existing flow; MP4 response up to 47 MiB.</p></div></div><p>Current post metadata is limited to video type and title; there is no post feed or repost route. Not in this pilot: private-account/security or inferred location data, account-management actions, photo downloads, and Stories. Interactive docs: <a href="/docs">/docs</a> · OpenAPI: <a href="/openapi.json">/openapi.json</a>.</p></div></section>
<section><h2>نماذج استخدام بلغات برمجة شائعة</h2><p>عنوان خدمة الاختبار هو <code>https://tikwahm-bot-new.onrender.com</code>؛ استبدل <code>YOUR_API_HOST</code> به في الأمثلة، وضع مفتاحك في متغير البيئة.</p>
<h3>cURL / Bash</h3><pre>curl --fail-with-body 'https://YOUR_API_HOST/api/v1/search/accounts?q=koriskdzhec' \
  -H "X-API-Key: $TIKWAHM_API_KEY"</pre>
<h3>Python</h3><pre>import os
import requests

base = "https://YOUR_API_HOST"
response = requests.get(
    f"{base}/api/v1/profile/tiktok",
    headers={"X-API-Key": os.environ["TIKWAHM_API_KEY"]},
    timeout=30,
)
response.raise_for_status()
print(response.json()["data"])</pre>
<h3>JavaScript (Node.js)</h3><pre>const base = "https://YOUR_API_HOST";
const response = await fetch(`${base}/api/v1/profile/tiktok`, {
  headers: { "X-API-Key": process.env.TIKWAHM_API_KEY }
});
if (!response.ok) throw new Error(`HTTP ${response.status}`);
const result = await response.json();
console.log(result.data);</pre>
<h3>PHP</h3><pre>&lt;?php
$ch = curl_init("https://YOUR_API_HOST/api/v1/profile/tiktok");
curl_setopt_array($ch, [
  CURLOPT_RETURNTRANSFER =&gt; true,
  CURLOPT_HTTPHEADER =&gt; ["X-API-Key: " . getenv("TIKWAHM_API_KEY")],
]);
$body = curl_exec($ch);
if ($body === false) { throw new RuntimeException(curl_error($ch)); }
$data = json_decode($body, true, flags: JSON_THROW_ON_ERROR);
print_r($data["data"]);
curl_close($ch);</pre>
<h3>Java</h3><pre>var client = java.net.http.HttpClient.newHttpClient();
var request = java.net.http.HttpRequest.newBuilder()
    .uri(java.net.URI.create("https://YOUR_API_HOST/api/v1/profile/tiktok"))
    .header("X-API-Key", System.getenv("TIKWAHM_API_KEY"))
    .GET().build();
var response = client.send(request, java.net.http.HttpResponse.BodyHandlers.ofString());
System.out.println(response.body());</pre>
<h3>Go</h3><pre>req, _ := http.NewRequest("GET", "https://YOUR_API_HOST/api/v1/profile/tiktok", nil)
req.Header.Set("X-API-Key", os.Getenv("TIKWAHM_API_KEY"))
resp, err := http.DefaultClient.Do(req)
if err != nil { log.Fatal(err) }
defer resp.Body.Close()
body, _ := io.ReadAll(resp.Body)
fmt.Println(string(body))</pre>
<h3>C#</h3><pre>using var client = new HttpClient();
client.DefaultRequestHeaders.Add("X-API-Key", Environment.GetEnvironmentVariable("TIKWAHM_API_KEY"));
var response = await client.GetAsync("https://YOUR_API_HOST/api/v1/profile/tiktok");
response.EnsureSuccessStatusCode();
Console.WriteLine(await response.Content.ReadAsStringAsync());</pre>
<h3>Ruby</h3><pre>require "net/http"
require "json"
uri = URI("https://YOUR_API_HOST/api/v1/profile/tiktok")
request = Net::HTTP::Get.new(uri)
request["X-API-Key"] = ENV.fetch("TIKWAHM_API_KEY")
response = Net::HTTP.start(uri.host, uri.port, use_ssl: true) { |http| http.request(request) }
raise response.body unless response.is_a?(Net::HTTPSuccess)
puts JSON.parse(response.body)["data"]</pre>
<h3>تنزيل الفيديو: cURL / Bash</h3><pre>curl --fail-with-body -X POST "https://tikwahm-bot-new.onrender.com/api/v1/media/video" \
  -H "X-API-Key: $TIKWAHM_API_KEY" -H "Content-Type: application/json" \
  -d '{"url":"https://www.tiktok.com/@creator/video/1234567890"}' --output video.mp4</pre>
<h3>تنزيل الفيديو: Python</h3><pre>import os
from pathlib import Path
import requests

response = requests.post(
    "https://tikwahm-bot-new.onrender.com/api/v1/media/video",
    headers={"X-API-Key": os.environ["TIKWAHM_API_KEY"]},
    json={"url": "https://www.tiktok.com/@creator/video/1234567890"},
    timeout=120,
)
response.raise_for_status()
Path("video.mp4").write_bytes(response.content)</pre>
<h3>بيانات المنشور فقط: cURL / Bash</h3><pre>curl --fail-with-body -X POST "https://tikwahm-bot-new.onrender.com/api/v1/media/video/metadata" \
  -H "X-API-Key: $TIKWAHM_API_KEY" -H "Content-Type: application/json" \
  -d '{"url":"https://www.tiktok.com/@creator/video/1234567890"}'</pre>
<h3>بيانات المنشور فقط: Python</h3><pre>response = requests.post(
    "https://tikwahm-bot-new.onrender.com/api/v1/media/video/metadata",
    headers={"X-API-Key": os.environ["TIKWAHM_API_KEY"]},
    json={"url": "https://www.tiktok.com/@creator/video/1234567890"},
    timeout=30,
)
response.raise_for_status()
print(response.json()["data"])  # {"type": "video", "title": "..."}</pre>
<h3>تنزيل الفيديو: JavaScript (Node.js)</h3><pre>import { writeFile } from "node:fs/promises";

const response = await fetch("https://tikwahm-bot-new.onrender.com/api/v1/media/video", {
  method: "POST",
  headers: { "X-API-Key": process.env.TIKWAHM_API_KEY, "Content-Type": "application/json" },
  body: JSON.stringify({ url: "https://www.tiktok.com/@creator/video/1234567890" })
});
if (!response.ok) throw new Error(`HTTP ${response.status}`);
await writeFile("video.mp4", Buffer.from(await response.arrayBuffer()));</pre>
<h3>تنزيل الفيديو: PHP</h3><pre>&lt;?php
$url = "https://tikwahm-bot-new.onrender.com/api/v1/media/video";
$body = json_encode(["url" =&gt; "https://www.tiktok.com/@creator/video/1234567890"], JSON_THROW_ON_ERROR);
$ch = curl_init($url);
curl_setopt_array($ch, [CURLOPT_RETURNTRANSFER =&gt; true, CURLOPT_POST =&gt; true,
  CURLOPT_POSTFIELDS =&gt; $body, CURLOPT_HTTPHEADER =&gt; [
    "X-API-Key: " . getenv("TIKWAHM_API_KEY"), "Content-Type: application/json"]]);
$video = curl_exec($ch);
if ($video === false || curl_getinfo($ch, CURLINFO_HTTP_CODE) !== 200) { throw new RuntimeException(curl_error($ch) ?: "Download failed"); }
file_put_contents("video.mp4", $video);
curl_close($ch);</pre>
<h3>تنزيل الفيديو: Java</h3><pre>var client = java.net.http.HttpClient.newHttpClient();
var body = "{\"url\":\"https://www.tiktok.com/@creator/video/1234567890\"}";
var request = java.net.http.HttpRequest.newBuilder()
    .uri(java.net.URI.create("https://tikwahm-bot-new.onrender.com/api/v1/media/video"))
    .header("X-API-Key", System.getenv("TIKWAHM_API_KEY"))
    .header("Content-Type", "application/json")
    .POST(java.net.http.HttpRequest.BodyPublishers.ofString(body)).build();
var response = client.send(request, java.net.http.HttpResponse.BodyHandlers.ofByteArray());
if (response.statusCode() != 200) throw new RuntimeException("HTTP " + response.statusCode());
java.nio.file.Files.write(java.nio.file.Path.of("video.mp4"), response.body());</pre>
<h3>تنزيل الفيديو: Go</h3><pre>payload := []byte(`{"url":"https://www.tiktok.com/@creator/video/1234567890"}`)
req, _ := http.NewRequest("POST", "https://tikwahm-bot-new.onrender.com/api/v1/media/video", bytes.NewReader(payload))
req.Header.Set("X-API-Key", os.Getenv("TIKWAHM_API_KEY"))
req.Header.Set("Content-Type", "application/json")
resp, err := http.DefaultClient.Do(req)
if err != nil { log.Fatal(err) }
defer resp.Body.Close()
if resp.StatusCode != http.StatusOK { log.Fatalf("HTTP %s", resp.Status) }
file, err := os.Create("video.mp4")
if err != nil { log.Fatal(err) }
defer file.Close()
if _, err := io.Copy(file, resp.Body); err != nil { log.Fatal(err) }</pre>
<h3>تنزيل الفيديو: C#</h3><pre>using var client = new HttpClient();
client.DefaultRequestHeaders.Add("X-API-Key", Environment.GetEnvironmentVariable("TIKWAHM_API_KEY"));
var json = "{\"url\":\"https://www.tiktok.com/@creator/video/1234567890\"}";
using var response = await client.PostAsync("https://tikwahm-bot-new.onrender.com/api/v1/media/video",
    new StringContent(json, System.Text.Encoding.UTF8, "application/json"));
response.EnsureSuccessStatusCode();
await File.WriteAllBytesAsync("video.mp4", await response.Content.ReadAsByteArrayAsync());</pre>
<h3>تنزيل الفيديو: Ruby</h3><pre>require "net/http"
require "json"
uri = URI("https://tikwahm-bot-new.onrender.com/api/v1/media/video")
request = Net::HTTP::Post.new(uri, {"X-API-Key" =&gt; ENV.fetch("TIKWAHM_API_KEY"), "Content-Type" =&gt; "application/json"})
request.body = JSON.generate({url: "https://www.tiktok.com/@creator/video/1234567890"})
response = Net::HTTP.start(uri.host, uri.port, use_ssl: true) { |http| http.request(request) }
raise response.body unless response.is_a?(Net::HTTPSuccess)
File.binwrite("video.mp4", response.body)</pre>
<div class="en"><h2>Common programming-language examples</h2><p>Replace <code>https://YOUR_API_HOST</code> with the test service URL. Put your key in an environment variable; the examples use the same JSON response shape.</p></div></section>
<section><h2>شكل الرد والأخطاء</h2><pre>{
  "data": {
    "username": "tiktok",
    "display_name": "TikTok",
    "followers": 0,
    "following": 0,
    "likes": 0,
    "user_id": "123456789",
    "account_type": "public"
  },
  "meta": {
    "api_version": "v1",
    "source": "FinTok public profile",
    "fetched_at": "2026-12-01T00:00:00+00:00",
    "cache_hit": false,
    "notice": "Public, third-party source data may be incomplete or change without notice."
  }
}</pre><p>الأخطاء الشائعة: <code>400</code> اسم مستخدم غير صحيح · <code>401</code> مفتاح مفقود/منتهي/غير صحيح · <code>429</code> تجاوز حد الطلبات · <code>503</code> مصدر خارجي غير متاح.</p>
<div class="en"><h2>Response and errors</h2><p>Typical errors: <code>400</code> invalid username · <code>401</code> missing/expired/invalid key · <code>429</code> rate limit exceeded · <code>503</code> upstream source unavailable. Use HTTPS and keep the key on your server.</p></div></section>
</main></body></html>'''
