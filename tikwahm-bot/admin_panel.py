"""Private Telegram admin panel for TikWahm subscribers, VIP access and storage.

The panel is intentionally limited to one configured Telegram user ID. It stores
only Telegram identifiers and basic display metadata; it never stores message
contents, payment credentials, or bot secrets.
"""

import asyncio
import copy
import json
import math
import os
import re
import tempfile
import time
from io import BytesIO
from urllib.parse import urlparse


ADMIN_USER_ID = 5653088167
CALLBACK_PREFIX = "adminpanel:"
SUBSCRIPTION_CHECK_CALLBACK = "subscription:check"
LEGACY_SUBSCRIPTION_CHECK_CALLBACK = f"{CALLBACK_PREFIX}subcheck"
MAX_STORAGE_BYTES = 900_000
MAX_USERS = 50_000
MAX_CHANNELS = 20
MAX_VIP_DURATION_DAYS = 3650
DEFAULT_VIP_TRIAL_DAYS = 7
BROADCAST_MAX_CHARS = 4000
MEMBERSHIP_CACHE_SECONDS = 20


def _empty_state():
    return {
        "version": 1,
        "users": {},
        "vip": {},
        "required_channels": [],
        "required_enabled": False,
        "vip_duration_days": 30,
        "vip_trial_enabled": False,
        "vip_trial_days": DEFAULT_VIP_TRIAL_DAYS,
        "vip_trial_claimed": {},
        "private_section_in_vip": False,
    }


def _numeric_id(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal() and 0 < len(value) <= 20


def validate_storage(payload):
    """Return a normalized, bounded storage object or raise ValueError."""
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("صيغة JSON غير مدعومة؛ يجب أن تكون version=1.")
    users = payload.get("users")
    vip = payload.get("vip")
    channels = payload.get("required_channels")
    if not isinstance(users, dict) or len(users) > MAX_USERS:
        raise ValueError("قائمة المستخدمين غير صالحة أو تجاوزت الحد.")
    if not isinstance(vip, dict) or len(vip) > MAX_USERS:
        raise ValueError("قائمة VIP غير صالحة أو تجاوزت الحد.")
    if not isinstance(channels, list) or len(channels) > MAX_CHANNELS:
        raise ValueError("قائمة القنوات غير صالحة أو تجاوزت الحد.")
    trial_claimed = payload.get("vip_trial_claimed", {})
    if not isinstance(trial_claimed, dict) or len(trial_claimed) > MAX_USERS:
        raise ValueError("سجل تجارب VIP غير صالح أو تجاوز الحد.")

    normalized_users = {}
    for key, record in users.items():
        user_id = str(key)
        if not _numeric_id(user_id) or not isinstance(record, dict):
            raise ValueError("تحتوي قائمة المستخدمين على معرّف أو سجل غير صالح.")
        normalized_users[user_id] = {
            "first_name": str(record.get("first_name") or "")[:128],
            "username": str(record.get("username") or "")[:64].lstrip("@"),
            "created_at": _finite_timestamp(record.get("created_at"), default=0),
        }

    normalized_vip = {}
    for key, record in vip.items():
        user_id = str(key)
        if not _numeric_id(user_id) or not isinstance(record, dict):
            raise ValueError("تحتوي قائمة VIP على معرّف أو سجل غير صالح.")
        expires_at = _finite_timestamp(record.get("expires_at"), default=None)
        granted_at = _finite_timestamp(record.get("granted_at"), default=0)
        if expires_at is None or expires_at <= 0:
            raise ValueError("تاريخ انتهاء عضوية VIP غير صالح.")
        normalized_vip[user_id] = {
            "expires_at": expires_at,
            "granted_at": granted_at,
            "granted_by": str(record.get("granted_by") or "")[:20],
        }

    normalized_channels = []
    seen_channel_ids = set()
    for channel in channels:
        if not isinstance(channel, dict):
            raise ValueError("سجل قناة غير صالح.")
        chat_id = str(channel.get("chat_id") or "")
        title = str(channel.get("title") or "قناة")[:128]
        username = str(channel.get("username") or "").lstrip("@")[:64]
        link = str(channel.get("link") or "")[:512]
        if not re.fullmatch(r"-?\d{1,24}", chat_id):
            raise ValueError("معرّف قناة غير صالح.")
        if chat_id in seen_channel_ids:
            continue
        parsed_link = urlparse(link)
        if parsed_link.scheme != "https" or parsed_link.hostname != "t.me":
            raise ValueError("رابط قناة غير صالح؛ يجب أن يكون رابط t.me آمنًا.")
        if not parsed_link.path or parsed_link.path == "/":
            raise ValueError("رابط القناة فارغ.")
        normalized_channels.append({
            "chat_id": chat_id,
            "title": title,
            "username": username,
            "link": link,
        })
        seen_channel_ids.add(chat_id)

    normalized_trial_claimed = {}
    for key, record in trial_claimed.items():
        user_id = str(key)
        if not _numeric_id(user_id) or not isinstance(record, dict):
            raise ValueError("يحتوي سجل تجارب VIP على معرّف أو سجل غير صالح.")
        claimed_at = _finite_timestamp(record.get("claimed_at"), default=None)
        if claimed_at is None or claimed_at < 0:
            raise ValueError("تاريخ استخدام تجربة VIP غير صالح.")
        normalized_trial_claimed[user_id] = {"claimed_at": claimed_at}

    duration = payload.get("vip_duration_days", 30)
    if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= MAX_VIP_DURATION_DAYS:
        raise ValueError(f"مدة VIP يجب أن تكون من 1 إلى {MAX_VIP_DURATION_DAYS} يومًا.")
    trial_days = payload.get("vip_trial_days", DEFAULT_VIP_TRIAL_DAYS)
    if isinstance(trial_days, bool) or not isinstance(trial_days, int) or not 1 <= trial_days <= MAX_VIP_DURATION_DAYS:
        raise ValueError(f"مدة تجربة VIP يجب أن تكون من 1 إلى {MAX_VIP_DURATION_DAYS} يومًا.")

    return {
        "version": 1,
        "users": normalized_users,
        "vip": normalized_vip,
        "required_channels": normalized_channels,
        "required_enabled": bool(payload.get("required_enabled", False)),
        "vip_duration_days": duration,
        "vip_trial_enabled": bool(payload.get("vip_trial_enabled", False)),
        "vip_trial_days": trial_days,
        "vip_trial_claimed": normalized_trial_claimed,
        "private_section_in_vip": bool(payload.get("private_section_in_vip", False)),
    }


def _finite_timestamp(value, default=0):
    if isinstance(value, bool):
        return default
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _to_ascii_digits(value):
    return str(value or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))


def _private_chat(message):
    return getattr(getattr(message, "chat", None), "type", None) == "private"


class AdminPanel:
    def __init__(self, bot, types, *, admin_user_id=ADMIN_USER_ID, storage_path, firestore_document=None):
        self.bot = bot
        self.types = types
        self.admin_user_id = int(admin_user_id)
        self.storage_path = str(storage_path)
        self.firestore_document = firestore_document
        self.state = _empty_state()
        self.pending = {}
        self.pending_import = None
        self.membership_cache = {}
        self._lock = asyncio.Lock()
        self._initialized = False
        self.bot.callback_query_handler(
            func=lambda call: bool(
                getattr(call, "data", None)
                and str(call.data).startswith(CALLBACK_PREFIX)
                and str(call.data) != LEGACY_SUBSCRIPTION_CHECK_CALLBACK
            )
        )(self.handle_callback)

    @staticmethod
    def _read_local_file(path):
        try:
            with open(path, "r", encoding="utf-8") as state_file:
                raw = state_file.read(MAX_STORAGE_BYTES + 1)
        except FileNotFoundError:
            return _empty_state()
        if len(raw.encode("utf-8")) > MAX_STORAGE_BYTES:
            raise RuntimeError("ملف لوحة الإدارة المحلي أكبر من الحد الآمن.")
        try:
            return validate_storage(json.loads(raw))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("ملف لوحة الإدارة المحلي غير صالح؛ أوقف التشغيل لتجنب فقد البيانات.") from exc

    async def initialize(self):
        if self._initialized:
            return
        if self.firestore_document is not None:
            try:
                snapshot = await asyncio.to_thread(self.firestore_document.get)
            except Exception as exc:
                raise RuntimeError("تعذرت قراءة تخزين لوحة الإدارة من Firestore.") from exc
            if snapshot.exists:
                try:
                    self.state = validate_storage(snapshot.to_dict() or {})
                except ValueError as exc:
                    raise RuntimeError("تخزين لوحة الإدارة في Firestore غير صالح؛ أوقف التشغيل لتجنب فقد البيانات.") from exc
            else:
                # Migrate an existing local JSON file once if the remote document
                # does not yet exist; otherwise initialize an empty remote record.
                candidate = await asyncio.to_thread(self._read_local_file, self.storage_path)
                try:
                    await asyncio.to_thread(self.firestore_document.create, candidate)
                    self.state = candidate
                except Exception:
                    # Another worker may have created the document at the same time.
                    try:
                        snapshot = await asyncio.to_thread(self.firestore_document.get)
                        if not snapshot.exists:
                            raise RuntimeError("تعذر إنشاء تخزين لوحة الإدارة في Firestore.")
                        self.state = validate_storage(snapshot.to_dict() or {})
                    except Exception as exc:
                        raise RuntimeError("تعذر استعادة تخزين لوحة الإدارة من Firestore.") from exc
        else:
            self.state = await asyncio.to_thread(self._read_local_file, self.storage_path)
            if not os.path.exists(self.storage_path):
                await self._persist(self.state)
        self._initialized = True

    def _serialized(self, state):
        data = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        if len(data) > MAX_STORAGE_BYTES:
            raise ValueError("حجم التخزين تجاوز الحد الآمن البالغ 900 كيلوبايت.")
        return data

    @staticmethod
    def _write_local_file(path, data):
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".tikwahm-admin-", suffix=".tmp", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as state_file:
                state_file.write(data)
                state_file.flush()
                os.fsync(state_file.fileno())
            os.replace(temp_path, path)
            os.chmod(path, 0o600)
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    async def _persist(self, state):
        normalized = validate_storage(state)
        data = self._serialized(normalized)
        if self.firestore_document is not None:
            try:
                await asyncio.to_thread(self.firestore_document.set, normalized)
            except Exception as exc:
                raise RuntimeError("تعذر حفظ تخزين لوحة الإدارة في Firestore.") from exc
        else:
            await asyncio.to_thread(self._write_local_file, self.storage_path, data)

    async def _commit_locked(self, candidate):
        normalized = validate_storage(candidate)
        await self._persist(normalized)
        self.state = normalized
        self.membership_cache.clear()

    async def track_user(self, user):
        if not self._initialized:
            return
        user_id = getattr(user, "id", None)
        if user_id is None:
            return
        key = str(user_id)
        if not _numeric_id(key):
            return
        first_name = str(getattr(user, "first_name", "") or "")[:128]
        username = str(getattr(user, "username", "") or "").lstrip("@")[:64]
        async with self._lock:
            existing = self.state["users"].get(key)
            if existing and existing.get("first_name", "") == first_name and existing.get("username", "") == username:
                return
            if existing is None and len(self.state["users"]) >= MAX_USERS:
                return
            candidate = copy.deepcopy(self.state)
            record = dict(candidate["users"].get(key) or {})
            record.update({
                "first_name": first_name,
                "username": username,
                "created_at": _finite_timestamp(record.get("created_at"), default=time.time()),
            })
            candidate["users"][key] = record
            try:
                await self._commit_locked(candidate)
            except Exception as exc:
                print(f"TikWahm admin user storage failed ({type(exc).__name__}).", flush=True)

    def is_admin(self, user_id):
        try:
            return int(user_id) == self.admin_user_id
        except (TypeError, ValueError, OverflowError):
            return False

    def is_vip(self, user_id, now=None):
        if user_id is None:
            return False
        now = time.time() if now is None else float(now)
        record = self.state.get("vip", {}).get(str(user_id))
        return bool(isinstance(record, dict) and _finite_timestamp(record.get("expires_at"), 0) > now)

    def vip_trial_available(self, user_id, now=None):
        if user_id is None or not self.state.get("vip_trial_enabled"):
            return False
        key = str(user_id)
        return (
            _numeric_id(key)
            and key not in self.state.get("vip_trial_claimed", {})
            and not self.is_vip(user_id, now=now)
        )

    def private_section_is_vip(self):
        return bool(self.state.get("private_section_in_vip", False))

    async def claim_vip_trial(self, user_id, *, at=None):
        now = time.time() if at is None else float(at)
        key = str(user_id)
        if not _numeric_id(key):
            return {"status": "invalid_user"}
        async with self._lock:
            candidate = copy.deepcopy(self.state)
            if not candidate.get("vip_trial_enabled"):
                return {"status": "disabled"}
            if self.is_vip(user_id, now=now):
                return {"status": "already_vip"}
            if key in candidate.get("vip_trial_claimed", {}):
                return {"status": "already_claimed"}
            days = candidate["vip_trial_days"]
            expires_at = now + days * 86400
            candidate["vip"][key] = {
                "expires_at": expires_at,
                "granted_at": now,
                "granted_by": "free_trial",
            }
            candidate["vip_trial_claimed"][key] = {"claimed_at": now}
            await self._commit_locked(candidate)
        return {"status": "started", "days": days, "expires_at": expires_at}

    def _vip_count(self, now=None):
        now = time.time() if now is None else float(now)
        return sum(
            1 for record in self.state.get("vip", {}).values()
            if isinstance(record, dict) and _finite_timestamp(record.get("expires_at"), 0) > now
        )

    def _main_markup(self):
        markup = self.types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            self.types.InlineKeyboardButton("اشتراك إجباري", callback_data="adminpanel:channels"),
            self.types.InlineKeyboardButton("إذاعة", callback_data="adminpanel:broadcast"),
        )
        markup.row(
            self.types.InlineKeyboardButton("إضافة VIP", callback_data="adminpanel:vip:add"),
            self.types.InlineKeyboardButton("إزالة VIP", callback_data="adminpanel:vip:remove"),
        )
        markup.row(
            self.types.InlineKeyboardButton("عدد VIP", callback_data="adminpanel:vip:count"),
            self.types.InlineKeyboardButton("مدة VIP", callback_data="adminpanel:vip:duration"),
        )
        markup.row(self.types.InlineKeyboardButton(
            "إعداد تجربة VIP المجانية", callback_data="adminpanel:vip:trial"
        ))
        private_toggle = (
            "فصل القسم الخاص عن VIP"
            if self.private_section_is_vip()
            else "دمج القسم الخاص مع VIP"
        )
        markup.row(self.types.InlineKeyboardButton(
            private_toggle, callback_data="adminpanel:vip:private_toggle"
        ))
        markup.row(
            self.types.InlineKeyboardButton("إضافة الكل إلى VIP", callback_data="adminpanel:vip:add_all"),
            self.types.InlineKeyboardButton("حذف كل VIP", callback_data="adminpanel:vip:clear"),
        )
        markup.row(
            self.types.InlineKeyboardButton("تصدير JSON", callback_data="adminpanel:storage:export"),
            self.types.InlineKeyboardButton("استيراد JSON", callback_data="adminpanel:storage:import"),
        )
        return markup

    def _channels_markup(self):
        markup = self.types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            self.types.InlineKeyboardButton("إضافة قناة", callback_data="adminpanel:channels:add"),
            self.types.InlineKeyboardButton("حذف قناة", callback_data="adminpanel:channels:remove"),
        )
        toggle_text = "إيقاف الإلزام" if self.state.get("required_enabled") else "تفعيل الإلزام"
        markup.add(self.types.InlineKeyboardButton(toggle_text, callback_data="adminpanel:channels:toggle"))
        markup.add(self.types.InlineKeyboardButton("رجوع للوحة", callback_data="adminpanel:open"))
        return markup

    def _confirm_markup(self, confirm_action, cancel_action="open"):
        markup = self.types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            self.types.InlineKeyboardButton("تأكيد", callback_data=f"adminpanel:{confirm_action}"),
            self.types.InlineKeyboardButton("إلغاء", callback_data=f"adminpanel:{cancel_action}"),
        )
        return markup

    def _main_text(self):
        active = self._vip_count()
        return (
            "لوحة إدارة TikWahm\n"
            f"المستخدمون المسجلون: {len(self.state['users'])}\n"
            f"أعضاء VIP النشطون: {active}\n"
            f"مدة VIP الافتراضية: {self.state['vip_duration_days']} يوم\n"
            f"التجربة المجانية: {'مفعّلة' if self.state.get('vip_trial_enabled') else 'متوقفة'} — {self.state['vip_trial_days']} أيام\n"
            f"القسم الخاص: {'ضمن VIP' if self.private_section_is_vip() else 'زر مستقل'}\n"
            f"الاشتراك الإجباري: {'مفعّل' if self.state.get('required_enabled') and self.state['required_channels'] else 'متوقف'}"
        )

    def _vip_trial_markup(self):
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        toggle_text = "إيقاف التجربة المجانية" if self.state.get("vip_trial_enabled") else "تفعيل التجربة المجانية"
        markup.add(self.types.InlineKeyboardButton(
            toggle_text, callback_data="adminpanel:vip:trial:toggle"
        ))
        markup.add(self.types.InlineKeyboardButton(
            "تعديل مدة التجربة بالأيام", callback_data="adminpanel:vip:trial:duration"
        ))
        markup.add(self.types.InlineKeyboardButton("رجوع للوحة", callback_data="adminpanel:open"))
        return markup

    def _vip_trial_text(self):
        status = "مفعّلة" if self.state.get("vip_trial_enabled") else "متوقفة"
        return (
            "إعداد تجربة VIP المجانية\n"
            f"الحالة: {status}\n"
            f"المدة: {self.state['vip_trial_days']} يومًا\n"
            f"المستخدمون الذين بدأوا التجربة: {len(self.state.get('vip_trial_claimed', {}))}\n"
            "يستطيع كل مستخدم استخدام التجربة مرة واحدة فقط."
        )

    def _channels_text(self):
        channels = self.state.get("required_channels", [])
        lines = [
            "إعداد الاشتراك الإجباري",
            f"الحالة: {'مفعّل' if self.state.get('required_enabled') and channels else 'متوقف'}",
            "أضف قناة يكون البوت فيها مشرفًا. للقناة الخاصة أرسل معرّفها ورابط الدعوة.",
        ]
        if channels:
            lines.append("\nالقنوات:")
            for index, channel in enumerate(channels, start=1):
                label = channel.get("title") or (f"@{channel['username']}" if channel.get("username") else "قناة")
                lines.append(f"{index}. {label} — {channel['chat_id']}")
        else:
            lines.append("\nلا توجد قنوات مضافة.")
        return "\n".join(lines)

    async def _show_panel(self, chat_id, message_id=None, *, channels=False, vip_trial=False):
        if channels:
            text, markup = self._channels_text(), self._channels_markup()
        elif vip_trial:
            text, markup = self._vip_trial_text(), self._vip_trial_markup()
        else:
            text, markup = self._main_text(), self._main_markup()
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup
                )
                return
            except Exception:
                pass
        await self.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)

    async def _read_required_channels(self):
        if not self.state.get("required_enabled"):
            return []
        return list(self.state.get("required_channels", []))

    async def check_membership(self, user_id, *, refresh=False):
        channels = await self._read_required_channels()
        if not channels:
            return True, []
        missing = []
        now = time.monotonic()
        for channel in channels:
            cache_key = (str(user_id), channel["chat_id"])
            cached = self.membership_cache.get(cache_key)
            if not refresh and cached and cached[0] > now:
                member = cached[1]
                error = cached[2]
            else:
                try:
                    member_info = await self.bot.get_chat_member(channel["chat_id"], int(user_id))
                    status = str(getattr(member_info, "status", "") or "").lower()
                    is_member_flag = getattr(member_info, "is_member", None)
                    member = status in {"creator", "administrator", "member"} or (
                        status == "restricted" and is_member_flag is True
                    )
                    error = False
                    self.membership_cache[cache_key] = (
                        now + MEMBERSHIP_CACHE_SECONDS, member, error
                    )
                except Exception as exc:
                    member = False
                    error = True
                    self.membership_cache.pop(cache_key, None)
                    print(f"Telegram getChatMember check failed ({type(exc).__name__}).", flush=True)
            if not member:
                missing.append({**channel, "verification_error": error})
        return not missing, missing

    def _gate_markup(self, channels):
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        for index, channel in enumerate(channels, start=1):
            title = str(channel.get("title") or f"القناة {index}")
            markup.add(self.types.InlineKeyboardButton(f"الاشتراك في {title}"[:64], url=channel["link"]))
        markup.add(self.types.InlineKeyboardButton("تحققت من الاشتراك", callback_data=SUBSCRIPTION_CHECK_CALLBACK))
        return markup

    def _gate_text(self, channels):
        if any(channel.get("verification_error") for channel in channels):
            intro = (
                "تعذر التحقق من عضويتك الآن. تأكد أن البوت مشرف في القنوات المطلوبة ثم اضغط إعادة التحقق."
            )
        else:
            intro = "لاستخدام البوت، اشترك في القنوات المطلوبة ثم اضغط «تحققت من الاشتراك»."
        return intro

    async def _send_subscription_gate(self, chat_id, user_id):
        _, missing = await self.check_membership(user_id)
        if not missing:
            return False
        await self.bot.send_message(
            chat_id=chat_id,
            text=self._gate_text(missing),
            reply_markup=self._gate_markup(missing),
        )
        return True

    async def intercept_update(self, update):
        """Track private users and enforce the channel gate before normal handlers."""
        message = getattr(update, "message", None)
        callback = getattr(update, "callback_query", None)
        inline_query = getattr(update, "inline_query", None)

        if message is not None:
            user = getattr(message, "from_user", None)
            user_id = getattr(user, "id", None)
            chat = getattr(message, "chat", None)
            if getattr(chat, "type", None) != "private" or user_id is None:
                return False
            await self.track_user(user)
            if self.is_admin(user_id) or getattr(message, "successful_payment", None) is not None:
                return False
            subscribed, missing = await self.check_membership(user_id)
            if subscribed:
                return False
            await self.bot.send_message(
                chat_id=chat.id,
                text=self._gate_text(missing),
                reply_markup=self._gate_markup(missing),
            )
            return True

        if callback is not None:
            user = getattr(callback, "from_user", None)
            user_id = getattr(user, "id", None)
            message = getattr(callback, "message", None)
            chat = getattr(message, "chat", None)
            if user_id is None or getattr(chat, "type", None) != "private":
                return False
            await self.track_user(user)
            if self.is_admin(user_id) or str(getattr(callback, "data", "")) in {
                SUBSCRIPTION_CHECK_CALLBACK,
                LEGACY_SUBSCRIPTION_CHECK_CALLBACK,
            }:
                return False
            subscribed, missing = await self.check_membership(user_id)
            if subscribed:
                return False
            try:
                await self.bot.answer_callback_query(
                    callback.id, text="اشترك بالقنوات المطلوبة أولًا.", show_alert=True
                )
            except Exception:
                pass
            await self.bot.send_message(
                chat_id=chat.id,
                text=self._gate_text(missing),
                reply_markup=self._gate_markup(missing),
            )
            return True

        if inline_query is not None:
            user = getattr(inline_query, "from_user", None)
            user_id = getattr(user, "id", None)
            if user_id is None or self.is_admin(user_id):
                return False
            subscribed, missing = await self.check_membership(user_id)
            if subscribed:
                return False
            channels_text = "\n".join(channel["link"] for channel in missing)
            result = self.types.InlineQueryResultArticle(
                id="subscription-required",
                title="اشترك بالقنوات المطلوبة أولًا",
                description="افتح محادثة البوت واشترك ثم أعد المحاولة.",
                input_message_content=self.types.InputTextMessageContent(
                    message_text=self._gate_text(missing) + ("\n" + channels_text if channels_text else "")
                ),
            )
            await self.bot.answer_inline_query(
                inline_query.id, [result], cache_time=0, is_personal=True
            )
            return True
        return False

    async def handle_subscription_check(self, callback):
        user = getattr(callback, "from_user", None)
        user_id = getattr(user, "id", None)
        message = getattr(callback, "message", None)
        chat = getattr(message, "chat", None)
        if user_id is None or getattr(chat, "type", None) != "private":
            await self.bot.answer_callback_query(
                callback.id, text="أكمل التحقق في المحادثة الخاصة مع البوت.", show_alert=True
            )
            return False
        await self.track_user(user)
        subscribed, missing = await self.check_membership(user_id, refresh=True)
        if subscribed:
            await self.bot.answer_callback_query(callback.id, text="تم التحقق من اشتراكك.")
            return True
        verification_error = any(channel.get("verification_error") for channel in missing)
        alert_text = (
            "تعذر التحقق من Telegram الآن؛ أعد المحاولة بعد قليل."
            if verification_error
            else "لم يظهر اشتراكك في كل القنوات المطلوبة بعد."
        )
        await self.bot.answer_callback_query(callback.id, text=alert_text, show_alert=True)
        await self.bot.send_message(
            chat_id=chat.id,
            text=self._gate_text(missing),
            reply_markup=self._gate_markup(missing),
        )
        return False

    async def handle_message(self, message, raw_text=None):
        user = getattr(message, "from_user", None)
        user_id = getattr(user, "id", None)
        text = str(raw_text if raw_text is not None else getattr(message, "text", "") or "").strip()
        if _private_chat(message) and user_id is not None:
            await self.track_user(user)
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
        if command in {"/admin", "/panel"}:
            if not _private_chat(message):
                await self.bot.reply_to(message, "لوحة الإدارة متاحة في المحادثة الخاصة فقط.")
            elif not self.is_admin(user_id):
                await self.bot.reply_to(message, "غير مصرح لك بفتح لوحة الإدارة.")
            else:
                self.pending.pop(self.admin_user_id, None)
                await self._show_panel(message.chat.id)
            return True
        if user_id is None or not self.is_admin(user_id) or not _private_chat(message):
            return False
        if text.lower() in {"/cancel", "الغاء", "إلغاء"}:
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(message.chat.id, "تم إلغاء الإجراء. استخدم /admin للعودة للوحة.")
            return True

        pending = self.pending.get(self.admin_user_id)
        if not pending:
            return False
        if pending == "vip_add":
            target_id = _to_ascii_digits(text).strip()
            if not _numeric_id(target_id):
                await self.bot.reply_to(message, "أرسل معرّف Telegram رقميًا صحيحًا، أو /cancel للإلغاء.")
                return True
            result = await self._grant_vip(target_id)
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(message.chat.id, result)
            return True
        if pending == "vip_remove":
            target_id = _to_ascii_digits(text).strip()
            if not _numeric_id(target_id):
                await self.bot.reply_to(message, "أرسل معرّف Telegram رقميًا صحيحًا، أو /cancel للإلغاء.")
                return True
            removed = await self._remove_vip(target_id)
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(message.chat.id, "تمت إزالة VIP." if removed else "هذا المستخدم ليس ضمن VIP.")
            return True
        if pending == "vip_duration":
            duration_text = _to_ascii_digits(text).strip()
            if not duration_text.isdecimal() or not 1 <= int(duration_text) <= MAX_VIP_DURATION_DAYS:
                await self.bot.reply_to(message, f"أرسل عدد أيام من 1 إلى {MAX_VIP_DURATION_DAYS}، أو /cancel للإلغاء.")
                return True
            async with self._lock:
                candidate = copy.deepcopy(self.state)
                candidate["vip_duration_days"] = int(duration_text)
                await self._commit_locked(candidate)
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(message.chat.id, f"تم ضبط مدة VIP الافتراضية على {duration_text} يومًا.")
            return True
        if pending == "vip_trial_duration":
            duration_text = _to_ascii_digits(text).strip()
            if not duration_text.isdecimal() or not 1 <= int(duration_text) <= MAX_VIP_DURATION_DAYS:
                await self.bot.reply_to(message, f"أرسل عدد أيام من 1 إلى {MAX_VIP_DURATION_DAYS}، أو /cancel للإلغاء.")
                return True
            async with self._lock:
                candidate = copy.deepcopy(self.state)
                candidate["vip_trial_days"] = int(duration_text)
                await self._commit_locked(candidate)
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(
                chat_id=message.chat.id,
                text=f"تم ضبط مدة تجربة VIP على {duration_text} يومًا.",
            )
            return True
        if pending == "channel_add":
            result = await self._add_channel_from_text(text)
            if result.startswith("تمت إضافة"):
                self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(message.chat.id, result)
            return True
        if pending == "channel_remove":
            index_text = _to_ascii_digits(text).strip()
            if not index_text.isdecimal():
                await self.bot.reply_to(message, "أرسل رقم القناة من القائمة، أو /cancel للإلغاء.")
                return True
            index = int(index_text) - 1
            async with self._lock:
                channels = self.state.get("required_channels", [])
                if index < 0 or index >= len(channels):
                    await self.bot.reply_to(message, "رقم القناة غير موجود في القائمة.")
                    return True
                candidate = copy.deepcopy(self.state)
                removed = candidate["required_channels"].pop(index)
                await self._commit_locked(candidate)
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(message.chat.id, f"تم حذف القناة: {removed.get('title', 'قناة')}.")
            return True
        if pending == "broadcast_text":
            if not text or len(text) > BROADCAST_MAX_CHARS:
                await self.bot.reply_to(message, f"أرسل نصًا من 1 إلى {BROADCAST_MAX_CHARS} حرف، أو /cancel للإلغاء.")
                return True
            self.pending.pop(self.admin_user_id, None)
            self.pending["broadcast_preview"] = text
            await self.bot.send_message(
                chat_id=message.chat.id,
                text=(f"معاينة الإذاعة ({len(text)} حرف):\n\n{text}\n\n"
                      f"ستُرسل إلى {len(self.state['users'])} مستخدمًا مسجلًا. هل تؤكد؟"),
                reply_markup=self._confirm_markup("broadcast:send", "broadcast:cancel"),
            )
            return True
        return False

    async def handle_document(self, message):
        user_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _private_chat(message) or not self.is_admin(user_id):
            return False
        if self.pending.get(self.admin_user_id) != "storage_import":
            return False
        document = getattr(message, "document", None)
        if document is None:
            return False
        name = str(getattr(document, "file_name", "") or "").lower()
        size = getattr(document, "file_size", 0) or 0
        if not name.endswith(".json") or size > MAX_STORAGE_BYTES:
            await self.bot.reply_to(message, "أرسل ملفًا بامتداد .json وحجم لا يتجاوز 900 كيلوبايت.")
            return True
        try:
            file_info = await self.bot.get_file(document.file_id)
            raw_bytes = await self.bot.download_file(file_info.file_path)
            if len(raw_bytes) > MAX_STORAGE_BYTES:
                raise ValueError("file_too_large")
            payload = validate_storage(json.loads(raw_bytes.decode("utf-8-sig")))
            self._serialized(payload)
        except Exception as exc:
            await self.bot.reply_to(message, f"تعذر قبول الملف: {str(exc)[:240]}")
            return True
        self.pending.pop(self.admin_user_id, None)
        self.pending_import = payload
        await self.bot.send_message(
            chat_id=message.chat.id,
            text=("تم فحص نسخة JSON دون تطبيقها.\n"
                  f"المستخدمون: {len(payload['users'])}\n"
                  f"أعضاء VIP: {sum(1 for item in payload['vip'].values() if item['expires_at'] > time.time())}\n"
                  f"القنوات الإلزامية: {len(payload['required_channels'])}\n\n"
                  "تأكيد الاستيراد سيستبدل بيانات لوحة الإدارة الحالية بهذه النسخة."),
            reply_markup=self._confirm_markup("storage:import:confirm", "storage:import:cancel"),
        )
        return True

    async def _grant_vip(self, user_id, *, at=None):
        now = time.time() if at is None else float(at)
        async with self._lock:
            candidate = copy.deepcopy(self.state)
            previous = candidate["vip"].get(user_id, {})
            base = max(now, _finite_timestamp(previous.get("expires_at"), default=0))
            expires_at = base + candidate["vip_duration_days"] * 86400
            candidate["vip"][user_id] = {
                "expires_at": expires_at,
                "granted_at": now,
                "granted_by": str(self.admin_user_id),
            }
            await self._commit_locked(candidate)
        return (
            f"تمت إضافة المستخدم {user_id} إلى VIP لمدة {self.state['vip_duration_days']} يومًا.\n"
            f"ينتهي الوصول في: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(expires_at))}"
        )

    async def _remove_vip(self, user_id):
        async with self._lock:
            if user_id not in self.state.get("vip", {}):
                return False
            candidate = copy.deepcopy(self.state)
            candidate["vip"].pop(user_id, None)
            await self._commit_locked(candidate)
        return True

    async def _add_all_vip(self):
        now = time.time()
        duration = self.state["vip_duration_days"] * 86400
        async with self._lock:
            candidate = copy.deepcopy(self.state)
            for user_id in candidate["users"]:
                previous = candidate["vip"].get(user_id, {})
                expires = max(now, _finite_timestamp(previous.get("expires_at"), default=0)) + duration
                candidate["vip"][user_id] = {
                    "expires_at": expires,
                    "granted_at": now,
                    "granted_by": str(self.admin_user_id),
                }
            await self._commit_locked(candidate)
        return len(self.state["users"])

    async def _clear_all_vip(self):
        async with self._lock:
            candidate = copy.deepcopy(self.state)
            count = len(candidate["vip"])
            candidate["vip"] = {}
            await self._commit_locked(candidate)
        return count

    @staticmethod
    def _valid_invite_link(link):
        parsed = urlparse(str(link or ""))
        if parsed.scheme != "https" or parsed.hostname != "t.me":
            return False
        path = parsed.path or ""
        return path.startswith("/+") or path.startswith("/joinchat/")

    async def _add_channel_from_text(self, text):
        parts = str(text or "").strip().split(maxsplit=1)
        if not parts:
            return "أرسل @username للقناة العامة، أو -100… مع رابط دعوة للقناة الخاصة."
        identifier = parts[0]
        invite_link = parts[1].strip() if len(parts) > 1 else ""
        if identifier.startswith("@"):
            if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", identifier):
                return "اسم القناة غير صالح؛ أرسل @username صحيحًا."
        elif not re.fullmatch(r"-100\d{5,20}", identifier):
            return "للقناة الخاصة أرسل معرّفًا يبدأ بـ -100 ثم مسافة ورابط الدعوة."
        try:
            chat = await self.bot.get_chat(identifier)
            if str(getattr(chat, "type", "")) != "channel":
                return "المعرّف لا يعود إلى قناة Telegram."
            me = await self.bot.get_me()
            bot_member = await self.bot.get_chat_member(chat.id, me.id)
            if str(getattr(bot_member, "status", "")).lower() not in {"administrator", "creator"}:
                return "اجعل البوت مشرفًا في القناة ثم أعد المحاولة."
        except Exception:
            return "تعذر الوصول للقناة؛ تحقق من المعرّف ومن إضافة البوت مشرفًا فيها."

        username = str(getattr(chat, "username", "") or "").lstrip("@")
        if username:
            link = f"https://t.me/{username}"
        elif self._valid_invite_link(invite_link):
            link = invite_link
        else:
            return "القناة خاصة؛ أرسل معرّفها متبوعًا برابط دعوة https://t.me/+… أو /joinchat/…"
        record = {
            "chat_id": str(chat.id),
            "title": str(getattr(chat, "title", "") or username or "قناة")[:128],
            "username": username,
            "link": link,
        }
        async with self._lock:
            candidate = copy.deepcopy(self.state)
            channels = candidate["required_channels"]
            if any(item["chat_id"] == record["chat_id"] for item in channels):
                return "هذه القناة مضافة بالفعل."
            if len(channels) >= MAX_CHANNELS:
                return f"وصلت إلى الحد الأقصى: {MAX_CHANNELS} قناة."
            channels.append(record)
            candidate["required_enabled"] = True
            await self._commit_locked(candidate)
        return f"تمت إضافة القناة وتفعيل الاشتراك الإجباري: {record['title']}."

    async def _broadcast(self, message_text, chat_id):
        async with self._lock:
            targets = list(self.state.get("users", {}).keys())
        sent = 0
        failed = 0
        for index, target in enumerate(targets):
            try:
                await self.bot.send_message(chat_id=int(target), text=message_text)
                sent += 1
            except Exception:
                failed += 1
            if index and index % 20 == 0:
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(0.05)
            if index % 100 == 99:
                try:
                    await self.bot.send_message(chat_id=chat_id, text=f"تقدّم الإذاعة: {index + 1}/{len(targets)}")
                except Exception:
                    pass
        await self.bot.send_message(
            chat_id=chat_id,
            text=f"انتهت الإذاعة. تم الإرسال إلى {sent} مستخدم، وتعذر الإرسال إلى {failed}."
        )

    async def handle_callback(self, call):
        user_id = getattr(getattr(call, "from_user", None), "id", None)
        message = getattr(call, "message", None)
        chat = getattr(message, "chat", None)
        if not self.is_admin(user_id) or getattr(chat, "type", None) != "private":
            await self.bot.answer_callback_query(call.id, text="هذه اللوحة مخصصة للإدارة.", show_alert=True)
            return
        await self.track_user(getattr(call, "from_user", None))
        action = str(getattr(call, "data", "") or "").removeprefix(CALLBACK_PREFIX)
        try:
            await self.bot.answer_callback_query(call.id)
        except Exception:
            pass

        if action == "open":
            await self._show_panel(chat.id, message.message_id)
        elif action == "channels":
            await self._show_panel(chat.id, message.message_id, channels=True)
        elif action == "channels:add":
            self.pending[self.admin_user_id] = "channel_add"
            await self.bot.send_message(
                chat_id=chat.id,
                text=("أرسل @username للقناة العامة. للقناة الخاصة أرسل معرّفها ورابط الدعوة، "
                      "مثل: -1001234567890 https://t.me/+invite. يجب أن يكون البوت مشرفًا."),
            )
        elif action == "channels:remove":
            channels = self.state.get("required_channels", [])
            if not channels:
                await self.bot.send_message(chat_id=chat.id, text="لا توجد قنوات لحذفها.")
            else:
                self.pending[self.admin_user_id] = "channel_remove"
                await self.bot.send_message(
                    chat_id=chat.id,
                    text="أرسل رقم القناة المراد حذفها من القائمة:\n" + "\n".join(
                        f"{i}. {c.get('title') or c.get('username') or c['chat_id']}"
                        for i, c in enumerate(channels, start=1)
                    ),
                )
        elif action == "channels:toggle":
            async with self._lock:
                candidate = copy.deepcopy(self.state)
                if not candidate["required_channels"]:
                    await self.bot.send_message(chat_id=chat.id, text="أضف قناة واحدة على الأقل قبل التفعيل.")
                else:
                    candidate["required_enabled"] = not candidate.get("required_enabled", False)
                    await self._commit_locked(candidate)
                    await self._show_panel(chat.id, channels=True)
        elif action == "subcheck":
            self.membership_cache = {
                key: value for key, value in self.membership_cache.items() if key[0] != str(user_id)
            }
            subscribed, missing = await self.check_membership(user_id, refresh=True)
            if subscribed:
                await self.bot.send_message(chat_id=chat.id, text="تم التحقق من اشتراكك. أرسل /start للمتابعة.")
            else:
                await self.bot.send_message(
                    chat_id=chat.id, text=self._gate_text(missing), reply_markup=self._gate_markup(missing)
                )
        elif action == "vip:add":
            self.pending[self.admin_user_id] = "vip_add"
            await self.bot.send_message(chat_id=chat.id, text="أرسل معرّف Telegram للمستخدم الذي تريد إضافته إلى VIP.")
        elif action == "vip:remove":
            self.pending[self.admin_user_id] = "vip_remove"
            await self.bot.send_message(chat_id=chat.id, text="أرسل معرّف Telegram للمستخدم الذي تريد إزالة VIP عنه.")
        elif action == "vip:count":
            await self.bot.send_message(
                chat_id=chat.id,
                text=f"أعضاء VIP النشطون: {self._vip_count()}\nإجمالي سجلات VIP بما فيها المنتهية: {len(self.state['vip'])}"
            )
        elif action == "vip:duration":
            self.pending[self.admin_user_id] = "vip_duration"
            await self.bot.send_message(
                chat_id=chat.id,
                text=f"أرسل مدة VIP الافتراضية بالأيام (1–{MAX_VIP_DURATION_DAYS}). تطبق على الإضافات التالية."
            )
        elif action == "vip:trial":
            await self._show_panel(chat.id, message.message_id, vip_trial=True)
        elif action == "vip:trial:toggle":
            async with self._lock:
                candidate = copy.deepcopy(self.state)
                candidate["vip_trial_enabled"] = not candidate.get("vip_trial_enabled", False)
                await self._commit_locked(candidate)
            await self._show_panel(chat.id, message.message_id, vip_trial=True)
        elif action == "vip:trial:duration":
            self.pending[self.admin_user_id] = "vip_trial_duration"
            await self.bot.send_message(
                chat_id=chat.id,
                text=f"أرسل مدة التجربة المجانية بالأيام (1–{MAX_VIP_DURATION_DAYS}). تطبق على التجارب الجديدة."
            )
        elif action == "vip:private_toggle":
            async with self._lock:
                candidate = copy.deepcopy(self.state)
                candidate["private_section_in_vip"] = not candidate.get("private_section_in_vip", False)
                await self._commit_locked(candidate)
            await self._show_panel(chat.id, message.message_id)
        elif action == "vip:add_all":
            count = len(self.state["users"])
            await self.bot.send_message(
                chat_id=chat.id,
                text=(f"تأكيد إضافة {count} مستخدم مسجل إلى VIP لمدة {self.state['vip_duration_days']} يومًا؟ "
                      "سيشمل الإجراء المستخدمين المسجلين فقط."),
                reply_markup=self._confirm_markup("vip:add_all:confirm"),
            )
        elif action == "vip:add_all:confirm":
            count = await self._add_all_vip()
            await self.bot.send_message(chat_id=chat.id, text=f"تمت إضافة {count} مستخدمًا مسجلًا إلى VIP.")
            await self._show_panel(chat.id)
        elif action == "vip:clear":
            await self.bot.send_message(
                chat_id=chat.id,
                text=f"تأكيد حذف جميع سجلات VIP ({len(self.state['vip'])})؟ لن تُحذف سجلات المستخدمين.",
                reply_markup=self._confirm_markup("vip:clear:confirm"),
            )
        elif action == "vip:clear:confirm":
            count = await self._clear_all_vip()
            await self.bot.send_message(chat_id=chat.id, text=f"تم حذف {count} سجلًا من قائمة VIP فقط.")
            await self._show_panel(chat.id)
        elif action == "broadcast":
            self.pending[self.admin_user_id] = "broadcast_text"
            await self.bot.send_message(chat_id=chat.id, text="أرسل نص الإذاعة (حتى 4000 حرف). لن يُرسل شيء قبل تأكيدك.")
        elif action == "broadcast:send":
            text = self.pending.pop("broadcast_preview", None)
            if not text:
                await self.bot.send_message(chat_id=chat.id, text="انتهت معاينة الإذاعة؛ ابدأها من جديد.")
                return
            await self.bot.send_message(chat_id=chat.id, text="بدأت الإذاعة بعد تأكيدك.")
            await self._broadcast(text, chat.id)
        elif action == "broadcast:cancel":
            self.pending.pop("broadcast_preview", None)
            await self.bot.send_message(chat_id=chat.id, text="تم إلغاء الإذاعة.")
        elif action == "storage:export":
            async with self._lock:
                state = copy.deepcopy(self.state)
            payload = self._serialized(state)
            await self.bot.send_document(
                chat_id=chat.id,
                document=self.types.InputFile(BytesIO(payload), file_name="tikwahm-storage.json"),
                caption=(f"نسخة تخزين TikWahm — {len(state['users'])} مستخدم، "
                         f"{self._vip_count()} عضو VIP نشط."),
            )
        elif action == "storage:import":
            self.pending[self.admin_user_id] = "storage_import"
            await self.bot.send_message(chat_id=chat.id, text="أرسل ملف التخزين JSON. سأفحصه أولًا ولن أستبدل البيانات إلا بعد تأكيد منفصل.")
        elif action == "storage:import:confirm":
            payload = self.pending_import
            if payload is None:
                await self.bot.send_message(chat_id=chat.id, text="لا توجد نسخة جاهزة للاستيراد.")
                return
            self.pending_import = None
            async with self._lock:
                await self._commit_locked(payload)
            await self.bot.send_message(chat_id=chat.id, text="تم استيراد نسخة JSON وحفظها.")
            await self._show_panel(chat.id)
        elif action == "storage:import:cancel":
            self.pending_import = None
            self.pending.pop(self.admin_user_id, None)
            await self.bot.send_message(chat_id=chat.id, text="تم إلغاء استيراد JSON؛ التخزين الحالي لم يتغير.")
        else:
            await self.bot.send_message(chat_id=chat.id, text="خيار غير معروف. استخدم /admin.")
