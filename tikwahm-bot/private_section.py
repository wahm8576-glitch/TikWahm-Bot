"""Private Telegram UI for temporary TikTok account cleanup actions.

All callback handlers are registered on the existing TikWahm bot instance.
No separate bot token, polling loop, database write, or persistent session store
is used here.
"""

import asyncio
import logging
import re
import secrets
import threading
import time

from private_actions import TikTokManager, extract_video_ids_from_text, parse_auth_input


LOGGER = logging.getLogger(__name__)
SESSION_INPUT_TTL_SECONDS = 10 * 60
PENDING_ACTION_TTL_SECONDS = 10 * 60
SESSION_IDLE_TTL_SECONDS = 60 * 60
MAX_SESSION_FILE_BYTES = 100_000
MAX_DELETE_COUNT = 500
MAX_DIRECT_VIDEO_IDS = 10
REPOST_PAGE_SIZE = 5
MAX_REPOST_CATALOG_ITEMS = 500
MAX_REPOST_CATALOG_PAGES = (MAX_REPOST_CATALOG_ITEMS + 29) // 30
MAX_ACTIVE_REPOST_CATALOGS = 100


class PrivateSection:
    def __init__(self, bot, types, send_rich_menu, user_language):
        self.bot = bot
        self.types = types
        self.send_rich_menu = send_rich_menu
        self.user_language = user_language

        # These credentials exist only in this Python process's memory.
        self.user_sessions = {}
        self.user_languages = {}
        self.expiry_handles = {}
        self.pending_sessions = {}
        self.pending_counts = {}
        self.pending_selections = {}
        self.confirmations = {}
        self.direct_actions = {}
        self.repost_catalogs = {}
        self.repost_loads = set()
        self.active_tasks = {}
        self.stop_events = {}
        self.verifying_users = set()

        self.bot.callback_query_handler(
            func=lambda call: bool(
                getattr(call, "data", None)
                and call.data.startswith("private:")
            )
        )(self.callback)

    @staticmethod
    def _now():
        return time.monotonic()

    @staticmethod
    def _short_token():
        return secrets.token_urlsafe(8)

    @staticmethod
    def _user_id(user):
        return getattr(user, "id", None)

    def _cancel_expiry(self, user_id):
        handle = self.expiry_handles.pop(user_id, None)
        if handle is not None:
            handle.cancel()

    def _schedule_expiry(self, user_id, manager):
        self._cancel_expiry(user_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.expiry_handles[user_id] = loop.call_later(
            SESSION_IDLE_TTL_SECONDS, self._expire_session, user_id, manager
        )

    def _expire_session(self, user_id, manager):
        session = self.user_sessions.get(user_id)
        if not session or session.get("manager") is not manager:
            self.expiry_handles.pop(user_id, None)
            return
        if session.get("expires_at", 0) > self._now():
            self._schedule_expiry(user_id, manager)
            return
        self.user_sessions.pop(user_id, None)
        self.expiry_handles.pop(user_id, None)
        self.pending_counts.pop(user_id, None)
        self._discard_user_actions(user_id)
        event = self.stop_events.get(user_id)
        task = self.active_tasks.get(user_id)
        if event is not None:
            event.set()
        if task is None:
            manager.close()

    def _touch_session(self, user_id):
        session = self.user_sessions.get(user_id)
        if not session:
            return None
        session["expires_at"] = self._now() + SESSION_IDLE_TTL_SECONDS
        self._schedule_expiry(user_id, session["manager"])
        return session

    @staticmethod
    def _chat_is_private(message):
        return getattr(getattr(message, "chat", None), "type", None) == "private"

    def _menu_keyboard(self, user_id, language):
        en = language == "en"
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        session = self._touch_session(user_id)
        if session:
            markup.add(
                self.types.InlineKeyboardButton(
                    "Delete likes" if en else "حذف الإعجابات",
                    callback_data="private:likes",
                ),
                self.types.InlineKeyboardButton(
                    "Delete reposts" if en else "حذف إعادة النشر",
                    callback_data="private:reposts",
                ),
            )
            if user_id in self.active_tasks:
                markup.add(
                    self.types.InlineKeyboardButton(
                        "Stop operation" if en else "إيقاف العملية",
                        callback_data="private:stop",
                    )
                )
            markup.add(
                self.types.InlineKeyboardButton(
                    "Log out and clear session" if en else "تسجيل الخروج ومسح الجلسة",
                    callback_data="private:logout",
                )
            )
        else:
            markup.add(
                self.types.InlineKeyboardButton(
                    "Connect TikTok session" if en else "ربط جلسة TikTok",
                    callback_data="private:connect",
                )
            )
        markup.add(
            self.types.InlineKeyboardButton(
                "Back" if en else "رجوع",
                callback_data="menu:home",
            )
        )
        return markup

    @staticmethod
    def _account_card_text(info, en):
        info = info if isinstance(info, dict) else {}
        missing = "not provided by TikTok" if en else "لم يقدمه رد TikTok"
        labels = (
            ("Name", "الاسم", info.get("name")),
            ("Username", "اليوزر", f"@{info['username']}" if info.get("username") else ""),
            ("TikTok ID", "المعرّف", info.get("uid")),
            ("Email", "البريد", info.get("email")),
            ("Phone", "الرقم", info.get("phone")),
        )
        lines = ["Account details" if en else "معلومات الحساب"]
        for english, arabic, value in labels:
            lines.append(f"{english if en else arabic}: {value or missing}")
        for key, english, arabic in (
            ("followers", "Followers", "المتابعون"),
            ("following", "Following", "يتابع"),
            ("likes", "Likes", "الإعجابات"),
            ("videos", "Videos", "الفيديوهات"),
        ):
            if info.get(key) not in (None, ""):
                lines.append(f"{english if en else arabic}: {info[key]}")
        if info.get("verified") is not None:
            verified = bool(info["verified"])
            lines.append(
                ("Verified: yes" if verified else "Verified: no")
                if en
                else ("موثّق: نعم" if verified else "موثّق: لا")
            )
        if info.get("bio"):
            lines.append(f"{'Bio' if en else 'النبذة'}: {str(info['bio'])[:300]}")
        return "\n".join(lines)

    @staticmethod
    def _fetch_repost_catalog(manager, info):
        uid = str(info.get("uid") or "")
        username = str(info.get("username") or "")
        sec_uid = str(info.get("sec_uid") or "")
        if not sec_uid:
            sec_uid = manager.get_sec_uid(uid, username)
        videos = []
        seen = set()
        cursor = 0
        truncated = False
        for _page in range(MAX_REPOST_CATALOG_PAGES):
            batch = manager.fetch_videos(
                uid,
                "reposts",
                count=30,
                cursor=cursor,
                sec_uid=sec_uid,
            )
            if not isinstance(batch, dict):
                return {"videos": [], "error": "list_unavailable", "truncated": False}
            if batch.get("error"):
                if not videos:
                    return {
                        "videos": [],
                        "error": str(batch["error"]),
                        "truncated": False,
                    }
                truncated = True
                break
            page_videos = batch.get("videos")
            if not isinstance(page_videos, list):
                page_videos = []
            if not page_videos:
                page_videos = [
                    {"id": video_id, "description": "", "cover_url": ""}
                    for video_id in batch.get("ids", [])
                ]
            for video in page_videos:
                if not isinstance(video, dict):
                    continue
                video_id = str(video.get("id") or "")
                if not re.fullmatch(r"\d{10,25}", video_id) or video_id in seen:
                    continue
                seen.add(video_id)
                videos.append(
                    {
                        "id": video_id,
                        "description": str(video.get("description") or "").strip()[:500],
                        "cover_url": str(video.get("cover_url") or ""),
                    }
                )
                if len(videos) >= MAX_REPOST_CATALOG_ITEMS:
                    truncated = bool(batch.get("has_more"))
                    return {
                        "videos": videos,
                        "error": "",
                        "truncated": truncated,
                        "sec_uid": sec_uid,
                    }
            if not batch.get("has_more"):
                break
            try:
                next_cursor = int(batch.get("cursor", cursor))
            except (TypeError, ValueError):
                next_cursor = cursor
            if next_cursor == cursor:
                truncated = True
                break
            cursor = next_cursor
        else:
            truncated = True
        return {
            "videos": videos,
            "error": "",
            "truncated": truncated,
            "sec_uid": sec_uid,
        }

    def _purge_repost_catalogs(self, user_id=None):
        now = self._now()
        for token, catalog in list(self.repost_catalogs.items()):
            if catalog.get("expires_at", 0) <= now or (
                user_id is not None and catalog.get("user_id") == user_id
            ):
                self.repost_catalogs.pop(token, None)

    async def _begin_repost_catalog(self, user_id, chat_id, en):
        if user_id in self.repost_loads:
            await self.bot.send_message(
                chat_id=chat_id,
                text="A repost list is already loading." if en else "قائمة الريبوست قيد التحميل بالفعل.",
            )
            return
        self.repost_loads.add(user_id)
        self._purge_repost_catalogs()
        session = self.user_sessions.get(user_id)
        if not session:
            self.repost_loads.discard(user_id)
            await self.bot.send_message(
                chat_id=chat_id,
                text="Connect a TikTok session first." if en else "اربط جلسة TikTok أولًا.",
            )
            return
        manager = session["manager"]
        self._purge_repost_catalogs(user_id=user_id)
        status = None
        try:
            status = await self.bot.send_message(
                chat_id=chat_id,
                text="Loading your repost list. No changes will be made." if en else "جارٍ جلب قائمة إعادة النشر؛ لن يُجرى أي تغيير.",
            )
            result = await asyncio.to_thread(
                self._fetch_repost_catalog,
                manager,
                session.get("info", {}),
            )
        except Exception as exc:
            LOGGER.warning(
                "Repost catalog wrapper failed (exception_type=%s)",
                type(exc).__name__,
            )
            result = {"videos": [], "error": "request_failed", "truncated": False}
        finally:
            self.repost_loads.discard(user_id)
        current = self.user_sessions.get(user_id)
        if not current or current.get("manager") is not manager:
            await self._edit_progress(
                status,
                chat_id,
                "The session changed while loading; no list or deletion was started."
                if en else "تغيّرت الجلسة أثناء التحميل؛ لم تُعرض قائمة ولم يبدأ أي حذف.",
                None,
            )
            return
        if not result.get("videos"):
            error = str(result.get("error") or "")
            if error:
                text = (
                    f"TikTok did not return a readable repost list ({error}). No deletion was attempted."
                    if en
                    else f"تعذر جلب قائمة ريبوست قابلة للقراءة من TikTok ({error})؛ لم يبدأ أي حذف."
                )
            else:
                text = "No reposts were returned by TikTok." if en else "لم يُرجع TikTok أي ريبوست لهذا الحساب."
            await self._edit_progress(
                status,
                chat_id,
                text,
                self._menu_keyboard(user_id, "en" if en else "ar"),
            )
            return
        self._purge_repost_catalogs(user_id=user_id)
        while len(self.repost_catalogs) >= MAX_ACTIVE_REPOST_CATALOGS:
            oldest = min(
                self.repost_catalogs,
                key=lambda key: self.repost_catalogs[key].get("expires_at", 0),
            )
            self.repost_catalogs.pop(oldest, None)
        token = self._short_token()
        catalog = {
            "user_id": user_id,
            "chat_id": chat_id,
            "manager": manager,
            "videos": result["videos"],
            "truncated": bool(result.get("truncated")),
            "created_at": self._now(),
            "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
            "control_message_id": status.message_id,
            "media_message_ids": [],
        }
        self.repost_catalogs[token] = catalog
        await self._show_repost_page(user_id, token, 0, en)

    def _repost_gallery_markup(self, token, page, page_count, en, truncated):
        markup = self.types.InlineKeyboardMarkup(row_width=2)
        buttons = []
        if page > 0:
            buttons.append(
                self.types.InlineKeyboardButton(
                    "Previous" if en else "السابق",
                    callback_data=f"private:repost:page:{token}:{page - 1}",
                )
            )
        if page + 1 < page_count:
            buttons.append(
                self.types.InlineKeyboardButton(
                    "Next" if en else "التالي",
                    callback_data=f"private:repost:page:{token}:{page + 1}",
                )
            )
        if buttons:
            markup.add(*buttons)
        markup.add(
            self.types.InlineKeyboardButton(
                "Choose numbers" if en else "اختيار أرقام",
                callback_data=f"private:repost:select:{token}",
            ),
            self.types.InlineKeyboardButton(
                "Choose count" if en else "اختيار عدد",
                callback_data=f"private:repost:count:{token}",
            ),
        )
        markup.add(
            self.types.InlineKeyboardButton(
                ("Select all shown" if en else "اختيار كل المعروض")
                if truncated
                else ("Select all" if en else "اختيار الكل"),
                callback_data=f"private:repost:all:{token}",
            ),
            self.types.InlineKeyboardButton(
                "Cancel" if en else "إلغاء",
                callback_data="private:cancel",
            ),
        )
        return markup

    async def _show_repost_page(self, user_id, token, page, en):
        catalog = self.repost_catalogs.get(token)
        if (
            not catalog
            or catalog.get("user_id") != user_id
            or catalog.get("expires_at", 0) <= self._now()
        ):
            return
        videos = catalog["videos"]
        page_count = max(1, (len(videos) + REPOST_PAGE_SIZE - 1) // REPOST_PAGE_SIZE)
        page = max(0, min(int(page), page_count - 1))
        for message_id in catalog.get("media_message_ids", []):
            try:
                await self.bot.delete_message(catalog["chat_id"], message_id)
            except Exception:
                pass
        catalog["media_message_ids"] = []
        start = page * REPOST_PAGE_SIZE
        page_videos = videos[start : start + REPOST_PAGE_SIZE]
        end = start + len(page_videos)
        header = (
            f"Reposted videos {start + 1}–{end} of {len(videos)} (page {page + 1}/{page_count}).\n"
            "Choose one or more global numbers; no deletion occurs until a separate confirmation."
            if en
            else f"فيديوهات إعادة النشر {start + 1}–{end} من {len(videos)} (الصفحة {page + 1}/{page_count}).\n"
            "اختر رقمًا أو عدة أرقام حسب الترقيم العام؛ لن يبدأ الحذف دون تأكيد مستقل."
        )
        lines = [header]
        for index, video in enumerate(page_videos, start=start + 1):
            description = video.get("description") or ("No description" if en else "بلا وصف")
            description = re.sub(r"\s+", " ", description)[:180]
            lines.append(f"\n{index}. ID {video['id']} — {description}")
        if catalog.get("truncated"):
            lines.append(
                "\nOnly the first 500 items could be loaded; “all” means all shown items."
                if en
                else "\nتم تحميل أول 500 عنصر فقط؛ خيار «الكل» يعني كل العناصر المعروضة فقط."
            )
        markup = self._repost_gallery_markup(token, page, page_count, en, catalog.get("truncated", False))
        try:
            await self.bot.edit_message_text(
                chat_id=catalog["chat_id"],
                message_id=catalog["control_message_id"],
                text="\n".join(lines),
                reply_markup=markup,
            )
        except Exception:
            return
        for index, video in enumerate(page_videos, start=start + 1):
            cover_url = video.get("cover_url")
            if not cover_url:
                continue
            caption = f"{index}. ID {video['id']}"
            if video.get("description"):
                caption += "\n" + re.sub(r"\s+", " ", video["description"])[:350]
            try:
                photo_message = await self.bot.send_photo(
                    chat_id=catalog["chat_id"], photo=cover_url, caption=caption
                )
                message_id = getattr(photo_message, "message_id", None)
                if message_id is not None:
                    catalog["media_message_ids"].append(message_id)
            except Exception:
                continue

    def _create_repost_confirmation(self, user_id, chat_id, catalog_token, indices, en):
        catalog = self.repost_catalogs.get(catalog_token)
        if (
            not catalog
            or catalog.get("user_id") != user_id
            or catalog.get("chat_id") != chat_id
            or catalog.get("expires_at", 0) <= self._now()
        ):
            return None, None
        unique_indices = []
        for index in indices:
            if index not in unique_indices and 0 <= index < len(catalog["videos"]):
                unique_indices.append(index)
        selected = [catalog["videos"][index] for index in unique_indices]
        if not selected:
            return None, None
        token = self._short_token()
        video_ids = [video["id"] for video in selected]
        numbers = [index + 1 for index in unique_indices]
        self.confirmations[token] = {
            "user_id": user_id,
            "chat_id": chat_id,
            "mode": "reposts",
            "count": len(video_ids),
            "direct_ids": video_ids,
            "catalog_token": catalog_token,
            "manager": catalog.get("manager"),
            "selected_numbers": numbers,
            "catalog_truncated": bool(catalog.get("truncated")),
            "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
        }
        id_preview = ", ".join(
            f"{number}: {video_id}"
            for number, video_id in list(zip(numbers, video_ids))[:12]
        )
        if len(video_ids) > 12:
            id_preview += (" … and " if en else " … و") + str(len(video_ids) - 12)
            id_preview += " more" if en else " أخرى"
        warning = (
            "\nThe list was capped; this does not include any items TikTok did not return."
            if en and catalog.get("truncated")
            else "\nالقائمة بلغت حد العرض؛ قد توجد عناصر أخرى لم يُرجعها TikTok."
            if catalog.get("truncated")
            else ""
        )
        text = (
            f"Confirm removing {len(video_ids)} repost(s). This changes your TikTok account.\n"
            f"Selected positions: {', '.join(map(str, numbers))}\nVideo IDs: {id_preview}"
            f"\nOnly these stored IDs will be sent to TikTok.{warning}"
            if en
            else f"تأكيد إزالة {len(video_ids)} ريبوست. سيغيّر ذلك حساب TikTok.\n"
            f"الأرقام المحددة: {', '.join(map(str, numbers))}\nمعرّفات الفيديو: {id_preview}"
            f"\nلن تُرسل إلى TikTok إلا هذه المعرّفات المحفوظة.{warning}"
        )
        return token, text

    async def send_menu(self, chat_id, user, reply_to_message_id=None, language=None):
        language = language or self.user_language(user)
        en = language == "en"
        user_id = self._user_id(user)
        self.user_languages[user_id] = language
        session = self._touch_session(user_id)
        if session:
            if str(chat_id) == str(user_id):
                text = (
                    "Private account tools\n"
                    + self._account_card_text(session.get("info", {}), True)
                    + "\n\nThe session stays in this bot process's memory only. Choose a cleanup action, or log out to clear it."
                    if en
                    else "أدوات الحساب في القسم الخاص\n"
                    + self._account_card_text(session.get("info", {}), False)
                    + "\n\nتظل الجلسة في ذاكرة عملية البوت فقط. اختر إجراءً أو سجّل الخروج لمسحها."
                )
            else:
                text = (
                    "Private account tools. Open the bot's private chat to view account details."
                    if en else "أدوات الحساب خاصة. افتح المحادثة الخاصة مع البوت لعرض المعلومات."
                )
        else:
            text = (
                "Private account tools\nConnect your own TikTok session to review the account, "
                "then choose a specific likes or reposts cleanup."
                if en
                else "أدوات الحساب في القسم الخاص\nيمكنك ربط جلسة حساب TikTok الذي تملكه، "
                "ثم اختيار تنظيف محدد للإعجابات أو إعادة النشر."
            )
        await self.send_rich_menu(
            chat_id,
            {"blocks": [{"type": "paragraph", "text": text}], "is_rtl": not en},
            reply_to_message_id=reply_to_message_id,
            reply_markup=self._menu_keyboard(self._user_id(user), language),
        )

    def _disclosure_markup(self, language):
        en = language == "en"
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            self.types.InlineKeyboardButton(
                "I understand and agree" if en else "أفهم وأوافق على المتابعة",
                callback_data="private:consent",
            ),
            self.types.InlineKeyboardButton(
                "Cancel" if en else "إلغاء",
                callback_data="private:cancel",
            ),
        )
        return markup

    def _confirmation_markup(self, token, language):
        en = language == "en"
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            self.types.InlineKeyboardButton(
                "Confirm deletion" if en else "تأكيد الحذف",
                callback_data=f"private:confirm:{token}",
            ),
            self.types.InlineKeyboardButton(
                "Cancel" if en else "إلغاء",
                callback_data="private:cancel",
            ),
        )
        return markup

    async def _send_disclosure(self, call, language):
        en = language == "en"
        text = (
            "Security notice: a TikTok Session ID or cookie can give access to your account. "
            "All supported formats contain the same sensitive account-access credential. "
            "If you continue, you will send it through Telegram to the TikWahm bot server. "
            "The bot will keep it only in this process's memory, not a database, to verify the "
            "account and perform only the cleanup action you later confirm. We will try to delete "
            "the message after receipt, but Telegram may still process or retain it. Log out to "
            "clear the in-memory session; it expires after one hour of inactivity and "
            "restarting the bot clears it. Use only your own "
            "account, and never send a session in a group. Consider revoking the session in TikTok "
            "security settings after use."
            if en
            else "تنبيه أمني: Session ID أو كوكيز TikTok قد تتيح الوصول إلى حسابك. كل التنسيقات "
            "المقبولة تحتوي بيانات دخول حساسة بالصلاحية نفسها. إذا تابعت، "
            "فسترسلها عبر Telegram إلى خادم بوت TikWahm. سيحتفظ بها البوت في ذاكرة هذه العملية "
            "فقط، لا في قاعدة بيانات، للتحقق من الحساب وتنفيذ عملية التنظيف التي تؤكدها لاحقًا. "
            "سنحاول حذف رسالة الجلسة بعد استلامها، لكن Telegram قد يعالجها أو يحتفظ بها. سجّل "
            "الخروج لمسح الجلسة من الذاكرة؛ تنتهي أيضًا بعد ساعة من عدم الاستخدام، وإعادة تشغيل "
            "البوت تمسحها. استخدم حسابك أنت "
            "فقط، ولا ترسل الجلسة في مجموعة. يُستحسن إبطال الجلسة من إعدادات أمان TikTok بعد الاستخدام."
        )
        await self.bot.send_message(
            chat_id=call.message.chat.id,
            text=text,
            reply_markup=self._disclosure_markup(language),
            reply_to_message_id=getattr(call.message, "message_id", None),
        )

    async def callback(self, call):
        message = getattr(call, "message", None)
        chat = getattr(message, "chat", None)
        user = getattr(call, "from_user", None)
        user_id = self._user_id(user)
        chat_id = getattr(chat, "id", None)
        language = self.user_language(user)
        en = language == "en"
        data = str(getattr(call, "data", "") or "")
        if getattr(chat, "type", None) != "private" or user_id is None:
            await self.bot.answer_callback_query(
                call.id,
                text="Open the bot's private chat first." if en else "افتح المحادثة الخاصة مع البوت أولًا.",
                show_alert=True,
            )
            return
        self.user_languages[user_id] = language
        self._touch_session(user_id)

        if data == "private:connect":
            if user_id in self.active_tasks:
                await self.bot.answer_callback_query(
                    call.id,
                    text="Stop the current operation first." if en else "أوقف العملية الحالية أولًا.",
                    show_alert=True,
                )
                return
            await self.bot.answer_callback_query(call.id)
            await self._send_disclosure(call, language)
            return

        if data == "private:consent":
            if user_id in self.verifying_users:
                await self.bot.answer_callback_query(
                    call.id,
                    text="Session verification is already running." if en else "يجري التحقق من جلسة بالفعل.",
                    show_alert=True,
                )
                return
            self.pending_sessions[user_id] = self._now() + SESSION_INPUT_TTL_SECONDS
            await self.bot.answer_callback_query(call.id)
            await self.bot.send_message(
                chat_id=chat_id,
                text=(
                    "Paste exactly as provided, in one of these formats: bare Session ID; full "
                    "Cookie header/text; one cookie name=value per line; or JSON cookie export. "
                    "Use /cancel to cancel."
                    if en
                    else "الصق البيانات كما نسختها بأحد التنسيقات: Session ID فقط، أو Cookie "
                    "header/text كامل، أو كل كوكي في سطر بصيغة name=value، أو تصدير JSON للكوكيز. "
                    "اكتب /cancel للإلغاء."
                ),
            )
            return

        if data == "private:cancel":
            self.pending_sessions.pop(user_id, None)
            self.pending_counts.pop(user_id, None)
            self.pending_selections.pop(user_id, None)
            self._discard_user_actions(user_id)
            await self.bot.answer_callback_query(call.id)
            await self.send_menu(chat_id, user, language=language)
            return

        if data == "private:likes" or data == "private:reposts":
            if user_id not in self.user_sessions:
                await self.bot.answer_callback_query(
                    call.id,
                    text="Connect a TikTok session first." if en else "اربط جلسة TikTok أولًا.",
                    show_alert=True,
                )
                return
            if user_id in self.active_tasks:
                await self.bot.answer_callback_query(
                    call.id,
                    text="An operation is already running." if en else "توجد عملية جارية بالفعل.",
                    show_alert=True,
                )
                return
            if data == "private:reposts":
                await self.bot.answer_callback_query(call.id)
                await self._begin_repost_catalog(user_id, chat_id, en)
                return
            mode = "likes"
            self.pending_counts[user_id] = {
                "mode": mode,
                "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
            }
            await self.bot.answer_callback_query(call.id)
            await self.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"How many recent {mode} should be removed? Send a number from 1 to {MAX_DELETE_COUNT}; "
                    "nothing will be removed until you confirm. Use /cancel to cancel."
                    if en
                    else f"كم إعجابًا حديثًا تريد حذفها؟ أرسل رقمًا من 1 إلى {MAX_DELETE_COUNT}. "
                    "لن يُحذف شيء حتى تضغط تأكيد الحذف. اكتب /cancel للإلغاء."
                ),
            )
            return

        if data == "private:stop":
            event = self.stop_events.get(user_id)
            if event is None:
                await self.bot.answer_callback_query(
                    call.id, text="No active operation." if en else "لا توجد عملية نشطة."
                )
                return
            event.set()
            await self.bot.answer_callback_query(
                call.id, text="Stop requested." if en else "تم طلب الإيقاف."
            )
            return

        if data.startswith("private:repost:"):
            self._purge_repost_catalogs()
            parts = data.split(":")
            if len(parts) < 4 or len(parts) > 5:
                await self.bot.answer_callback_query(
                    call.id, text="Invalid selection." if en else "اختيار غير صالح.", show_alert=True
                )
                return
            action = parts[2]
            catalog_token = parts[3]
            catalog = self.repost_catalogs.get(catalog_token)
            if (
                not catalog
                or catalog.get("user_id") != user_id
                or catalog.get("chat_id") != chat_id
                or catalog.get("expires_at", 0) <= self._now()
            ):
                await self.bot.answer_callback_query(
                    call.id,
                    text="This repost list expired." if en else "انتهت صلاحية قائمة الريبوست.",
                    show_alert=True,
                )
                return
            if action == "page" and len(parts) == 5:
                try:
                    page = int(parts[4])
                except ValueError:
                    page = -1
                if page < 0:
                    await self.bot.answer_callback_query(
                        call.id, text="Invalid page." if en else "صفحة غير صالحة.", show_alert=True
                    )
                    return
                await self.bot.answer_callback_query(call.id)
                await self._show_repost_page(user_id, catalog_token, page, en)
                return
            if action == "select" and len(parts) == 4:
                self.pending_counts.pop(user_id, None)
                self.pending_selections[user_id] = {
                    "catalog_token": catalog_token,
                    "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
                }
                await self.bot.answer_callback_query(call.id)
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"Send one or more listed numbers separated by commas (1–{len(catalog['videos'])}), e.g. 1,3,5."
                        if en
                        else f"أرسل رقمًا أو أرقامًا مفصولة بفواصل (من 1 إلى {len(catalog['videos'])})، مثال: 1،3،5."
                    ),
                )
                return
            if action == "count" and len(parts) == 4:
                self.pending_selections.pop(user_id, None)
                self.pending_counts[user_id] = {
                    "mode": "reposts",
                    "catalog_token": catalog_token,
                    "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
                }
                await self.bot.answer_callback_query(call.id)
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"Send how many from the top of TikTok's displayed list (1–{len(catalog['videos'])}); you will review the exact IDs before confirming."
                        if en
                        else f"أرسل العدد المطلوب من أعلى قائمة TikTok المعروضة (1–{len(catalog['videos'])})؛ ستراجع معرّفاتها قبل التأكيد."
                    ),
                )
                return
            if action == "all" and len(parts) == 4:
                self.pending_counts.pop(user_id, None)
                self.pending_selections.pop(user_id, None)
                token, text = self._create_repost_confirmation(
                    user_id,
                    chat_id,
                    catalog_token,
                    range(len(catalog["videos"])),
                    en,
                )
                if not token:
                    await self.bot.answer_callback_query(
                        call.id, text="No items to select." if en else "لا توجد عناصر للاختيار.", show_alert=True
                    )
                    return
                await self.bot.answer_callback_query(call.id)
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=self._confirmation_markup(token, language),
                )
                return
            await self.bot.answer_callback_query(
                call.id, text="Unknown repost action." if en else "خيار ريبوست غير معروف.", show_alert=True
            )
            return

        if data == "private:logout":
            session = self.user_sessions.pop(user_id, None)
            self._cancel_expiry(user_id)
            self.pending_sessions.pop(user_id, None)
            self.pending_counts.pop(user_id, None)
            self.pending_selections.pop(user_id, None)
            self._discard_user_actions(user_id)
            event = self.stop_events.get(user_id)
            task = self.active_tasks.get(user_id)
            if event is not None:
                event.set()
            if session and task is None:
                session["manager"].close()
            await self.bot.answer_callback_query(call.id)
            text = (
                "The session was removed from the bot's in-memory session table. "
                "Any active request was asked to stop; its current network request may finish first."
                if en
                else "أُزيلت الجلسة من قائمة جلسات البوت في الذاكرة. طُلب إيقاف أي عملية جارية؛ "
                "وقد ينتهي طلب الشبكة الحالي أولًا."
            )
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=self._menu_keyboard(user_id, language),
            )
            return

        if data.startswith("private:confirm:"):
            token = data.removeprefix("private:confirm:")
            action = self.confirmations.get(token)
            if (
                not action
                or action.get("user_id") != user_id
                or action.get("chat_id") != chat_id
                or action.get("expires_at", 0) <= self._now()
            ):
                await self.bot.answer_callback_query(
                    call.id,
                    text="This confirmation expired." if en else "انتهت صلاحية التأكيد.",
                    show_alert=True,
                )
                return
            session = self.user_sessions.get(user_id)
            if not session or (
                action.get("manager") is not None
                and session.get("manager") is not action["manager"]
            ):
                await self.bot.answer_callback_query(
                    call.id,
                    text="The session is no longer available or has changed." if en else "لم تعد الجلسة متاحة أو تغيّرت.",
                    show_alert=True,
                )
                return
            if user_id in self.active_tasks:
                await self.bot.answer_callback_query(
                    call.id,
                    text="An operation is already running." if en else "توجد عملية جارية بالفعل.",
                    show_alert=True,
                )
                return
            event = threading.Event()
            try:
                task = asyncio.create_task(
                    self._run_cleanup(
                        user_id,
                        chat_id,
                        action["mode"],
                        action["count"],
                        event,
                        direct_ids=action.get("direct_ids"),
                    )
                )
            except Exception:
                await self.bot.answer_callback_query(
                    call.id,
                    text="Could not start the operation; your confirmation is still available."
                    if en else "تعذر بدء العملية؛ ما زال التأكيد متاحًا.",
                    show_alert=True,
                )
                return
            self.confirmations.pop(token, None)
            catalog_token = action.get("catalog_token")
            if catalog_token:
                self.repost_catalogs.pop(catalog_token, None)
            self.stop_events[user_id] = event
            self.active_tasks[user_id] = task
            await self.bot.answer_callback_query(
                call.id, text="Cleanup started." if en else "بدأت عملية التنظيف."
            )
            return

        if data.startswith("private:direct:"):
            parts = data.split(":", 3)
            if len(parts) != 4 or parts[2] not in {"likes", "reposts"}:
                await self.bot.answer_callback_query(
                    call.id, text="Invalid action." if en else "خيار غير صالح.", show_alert=True
                )
                return
            _, _, mode, token = parts
            direct = self.direct_actions.pop(token, None)
            if (
                not direct
                or direct.get("user_id") != user_id
                or direct.get("chat_id") != chat_id
                or direct.get("expires_at", 0) <= self._now()
            ):
                await self.bot.answer_callback_query(
                    call.id, text="This video list expired." if en else "انتهت صلاحية قائمة الفيديوهات.", show_alert=True
                )
                return
            confirm_token = self._short_token()
            self.confirmations[confirm_token] = {
                "user_id": user_id,
                "chat_id": chat_id,
                "mode": mode,
                "count": len(direct["video_ids"]),
                "direct_ids": direct["video_ids"],
                "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
            }
            await self.bot.answer_callback_query(call.id)
            action_name = "likes" if mode == "likes" else "reposts"
            text = (
                f"Confirm removing {action_name} from {len(direct['video_ids'])} selected video(s). "
                "This changes your TikTok account."
                if en
                else f"تأكيد إزالة {('الإعجابات' if mode == 'likes' else 'إعادة النشر')} "
                f"عن {len(direct['video_ids'])} فيديو محدد. سيؤدي ذلك إلى تغيير حساب TikTok."
            )
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=self._confirmation_markup(confirm_token, language),
            )
            return

        await self.bot.answer_callback_query(
            call.id, text="Unknown action." if en else "خيار غير معروف.", show_alert=True
        )

    def _discard_user_actions(self, user_id):
        self.pending_selections.pop(user_id, None)
        for mapping in (self.confirmations, self.direct_actions, self.repost_catalogs):
            for token, action in list(mapping.items()):
                if action.get("user_id") == user_id:
                    mapping.pop(token, None)

    async def handle_message(self, message, raw_text):
        """Consume only messages expected by this private section."""
        user = getattr(message, "from_user", None)
        user_id = self._user_id(user)
        if user_id is None:
            return False
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        language = self.user_language(user)
        self.user_languages[user_id] = language
        self._touch_session(user_id)
        en = language == "en"
        if user_id in self.verifying_users:
            await self.bot.reply_to(
                message,
                "Verification is already running." if en else "يجري التحقق من الجلسة بالفعل.",
            )
            return True
        pending_session = self.pending_sessions.get(user_id)
        pending_count = self.pending_counts.get(user_id)
        pending_selection = self.pending_selections.get(user_id)
        if pending_session is None and pending_count is None and pending_selection is None:
            return False
        if not self._chat_is_private(message):
            await self.bot.reply_to(
                message,
                "Use the bot's private chat for this step." if en else "أكمل هذه الخطوة في المحادثة الخاصة مع البوت.",
            )
            return True

        text = str(raw_text or "").strip()
        if text.casefold() in {"/cancel", "cancel", "إلغاء"}:
            self.pending_sessions.pop(user_id, None)
            self.pending_counts.pop(user_id, None)
            self.pending_selections.pop(user_id, None)
            await self.bot.reply_to(message, "Cancelled." if en else "تم الإلغاء.")
            return True

        if pending_session is not None:
            if pending_session <= self._now():
                self.pending_sessions.pop(user_id, None)
                await self.bot.reply_to(
                    message,
                    "The session prompt expired; open the private section to try again."
                    if en else "انتهت مهلة إدخال الجلسة؛ افتح القسم الخاص للمحاولة مجددًا.",
                )
                return True
            if user_id in self.verifying_users:
                await self.bot.reply_to(
                    message,
                    "Verification is already running." if en else "يجري التحقق من الجلسة بالفعل.",
                )
                return True
            self.pending_sessions.pop(user_id, None)
            self.verifying_users.add(user_id)
            deleted = await self._try_delete_message(chat_id, getattr(message, "message_id", None))
            status = await self.bot.send_message(
                chat_id=chat_id,
                text="Checking the TikTok session…" if en else "جارٍ التحقق من جلسة TikTok…",
            )
            manager = None
            try:
                parsed = parse_auth_input(text)
                manager = TikTokManager(parsed["cookies"])
                info = await asyncio.to_thread(manager.get_account_info)
                if not info.get("valid"):
                    manager.close()
                    manager = None
                    result = (
                        "The session could not be verified. Check that it is current and belongs to TikTok."
                        if en else "تعذر التحقق من الجلسة. تأكد أنها صالحة وحديثة وتخص TikTok."
                    )
                else:
                    old_session = self.user_sessions.get(user_id)
                    old_task = self.active_tasks.get(user_id)
                    old_event = self.stop_events.get(user_id)
                    self._discard_user_actions(user_id)
                    self.pending_counts.pop(user_id, None)
                    self.pending_selections.pop(user_id, None)
                    if old_event is not None:
                        old_event.set()
                    self.user_sessions[user_id] = {
                        "manager": manager,
                        "info": info,
                        "expires_at": self._now() + SESSION_IDLE_TTL_SECONDS,
                    }
                    self._schedule_expiry(user_id, manager)
                    if old_session and old_task is None:
                        old_session["manager"].close()
                    manager = None
                    result = (
                        f"Session verified for @{info.get('username') or 'TikTok account'}.\n\n"
                        + self._account_card_text(info, True)
                        + "\n\nEmail and phone are shown only if TikTok returned them."
                        if en
                        else f"تم التحقق من جلسة @{info.get('username') or 'حساب TikTok'}.\n\n"
                        + self._account_card_text(info, False)
                        + "\n\nيظهر البريد والرقم فقط إذا أعادهما رد TikTok."
                    )
            except ValueError:
                result = (
                    "Invalid session format. Only TikTok session cookies are accepted."
                    if en else "صيغة الجلسة غير صحيحة. تُقبل كوكيز جلسة TikTok فقط."
                )
            except Exception:
                result = (
                    "The session could not be verified right now. No cleanup was performed."
                    if en else "تعذر التحقق من الجلسة الآن؛ لم تُنفّذ أي عملية تنظيف."
                )
            finally:
                if manager is not None:
                    manager.close()
                self.verifying_users.discard(user_id)
            if not deleted:
                result += (
                    " Delete the sent session message from this chat manually and revoke the session if needed."
                    if en else " تعذر حذف رسالة الجلسة تلقائيًا؛ احذفها يدويًا من المحادثة وأبطل الجلسة من TikTok عند الحاجة."
                )
            await self.bot.edit_message_text(
                chat_id=chat_id,
                message_id=status.message_id,
                text=result,
                reply_markup=self._menu_keyboard(user_id, language),
            )
            return True

        if pending_selection is not None:
            if pending_selection.get("expires_at", 0) <= self._now():
                self.pending_selections.pop(user_id, None)
                await self.bot.reply_to(
                    message,
                    "The number-selection prompt expired." if en else "انتهت مهلة اختيار الأرقام.",
                )
                return True
            catalog_token = pending_selection.get("catalog_token")
            catalog = self.repost_catalogs.get(catalog_token)
            if (
                not catalog
                or catalog.get("user_id") != user_id
                or catalog.get("chat_id") != chat_id
                or catalog.get("expires_at", 0) <= self._now()
            ):
                self.pending_selections.pop(user_id, None)
                await self.bot.reply_to(
                    message,
                    "The repost list expired; open it again."
                    if en else "انتهت قائمة الريبوست؛ افتحها مجددًا.",
                )
                return True
            if text.casefold() in {"all", "الكل", "كلها"}:
                indices = list(range(len(catalog["videos"])))
            else:
                normalized = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
                parts = [part for part in re.split(r"[,،\s]+", normalized.strip()) if part]
                if not parts or any(not part.isdecimal() for part in parts):
                    await self.bot.reply_to(
                        message,
                        "Send numbers separated by commas, such as 1,3,5, or send all."
                        if en else "أرسل أرقامًا مفصولة بفواصل مثل 1،3،5، أو أرسل «الكل».",
                    )
                    return True
                numbers = []
                for part in parts:
                    number = int(part)
                    if number not in numbers:
                        numbers.append(number)
                if any(number < 1 or number > len(catalog["videos"]) for number in numbers):
                    await self.bot.reply_to(
                        message,
                        f"Choose numbers from 1 to {len(catalog['videos'])}."
                        if en else f"اختر أرقامًا من 1 إلى {len(catalog['videos'])}.",
                    )
                    return True
                indices = [number - 1 for number in numbers]
            token, confirmation_text = self._create_repost_confirmation(
                user_id, chat_id, catalog_token, indices, en
            )
            self.pending_selections.pop(user_id, None)
            if not token:
                await self.bot.reply_to(
                    message, "No reposts selected." if en else "لم يتم اختيار أي ريبوست."
                )
                return True
            await self.bot.send_message(
                chat_id=chat_id,
                text=confirmation_text,
                reply_markup=self._confirmation_markup(token, language),
            )
            return True

        if pending_count is not None:
            if pending_count.get("expires_at", 0) <= self._now():
                self.pending_counts.pop(user_id, None)
                await self.bot.reply_to(
                    message,
                    "The count prompt expired." if en else "انتهت مهلة تحديد العدد.",
                )
                return True
            digits = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
            if not digits.isdecimal():
                await self.bot.reply_to(
                    message,
                    f"Send a whole number from 1 to {MAX_DELETE_COUNT}."
                    if en else f"أرسل عددًا صحيحًا من 1 إلى {MAX_DELETE_COUNT}.",
                )
                return True
            count = int(digits)
            if not 1 <= count <= MAX_DELETE_COUNT:
                await self.bot.reply_to(
                    message,
                    f"Choose a number from 1 to {MAX_DELETE_COUNT}."
                    if en else f"اختر عددًا من 1 إلى {MAX_DELETE_COUNT}.",
                )
                return True
            if pending_count.get("mode") == "reposts":
                catalog_token = pending_count.get("catalog_token")
                catalog = self.repost_catalogs.get(catalog_token)
                if (
                    not catalog
                    or catalog.get("user_id") != user_id
                    or catalog.get("chat_id") != chat_id
                    or catalog.get("expires_at", 0) <= self._now()
                ):
                    self.pending_counts.pop(user_id, None)
                    await self.bot.reply_to(
                        message,
                        "The repost list expired; open it again."
                        if en else "انتهت قائمة الريبوست؛ افتحها مجددًا.",
                    )
                    return True
                if count > len(catalog["videos"]):
                    await self.bot.reply_to(
                        message,
                        f"TikTok returned only {len(catalog['videos'])} listed item(s); choose a smaller count."
                        if en else f"أعاد TikTok {len(catalog['videos'])} عنصرًا فقط؛ اختر عددًا أقل.",
                    )
                    return True
                token, confirmation_text = self._create_repost_confirmation(
                    user_id, chat_id, catalog_token, range(count), en
                )
                self.pending_counts.pop(user_id, None)
                if not token:
                    await self.bot.reply_to(
                        message, "No reposts selected." if en else "لم يتم اختيار أي ريبوست."
                    )
                    return True
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=confirmation_text,
                    reply_markup=self._confirmation_markup(token, language),
                )
                return True
            if user_id not in self.user_sessions:
                self.pending_counts.pop(user_id, None)
                await self.bot.reply_to(
                    message,
                    "The session is no longer available; connect again."
                    if en else "لم تعد الجلسة متاحة؛ أعد ربطها.",
                )
                return True
            self.pending_counts.pop(user_id, None)
            token = self._short_token()
            mode = pending_count["mode"]
            self.confirmations[token] = {
                "user_id": user_id,
                "chat_id": chat_id,
                "mode": mode,
                "count": count,
                "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
            }
            action_name = "likes" if mode == "likes" else "reposts"
            text = (
                f"Confirm removing up to {count} recent {action_name}. "
                "This changes your TikTok account and may not be reversible."
                if en else f"تأكيد حذف ما يصل إلى {count} من "
                f"{('الإعجابات' if mode == 'likes' else 'عمليات إعادة النشر')} الحديثة. "
                "سيغيّر ذلك حساب TikTok وقد لا يمكن التراجع عنه."
            )
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=self._confirmation_markup(token, language),
            )
            return True
        return False

    async def handle_document(self, message):
        """Accept a small text/JSON cookie export only after private-chat consent."""
        user = getattr(message, "from_user", None)
        user_id = self._user_id(user)
        document = getattr(message, "document", None)
        if user_id is None or document is None:
            return False

        language = self.user_language(user)
        en = language == "en"
        self.user_languages[user_id] = language
        pending_session = self.pending_sessions.get(user_id)
        if pending_session is None:
            if not self._chat_is_private(message):
                return False
            file_name = str(getattr(document, "file_name", "") or "").lower()
            mime_type = str(getattr(document, "mime_type", "") or "").lower()
            looks_like_export = file_name.endswith((".txt", ".json")) or mime_type in {
                "text/plain", "application/json", "text/json", "application/octet-stream"
            }
            if not looks_like_export:
                return False
            await self.bot.reply_to(
                message,
                (
                    "This file was not downloaded or processed. Open the private section, choose "
                    "Connect TikTok session, review the security notice, and agree before sending "
                    "a .txt or .json export. If this file contains a session, remove its message "
                    "from this chat and revoke that session if needed."
                    if en
                    else "لم أحمّل هذا الملف أو أعالجه. افتح القسم الخاص، واختر «ربط جلسة TikTok»، "
                    "واقرأ التنبيه الأمني ووافق عليه قبل إرسال تصدير .txt أو .json. إذا كان الملف "
                    "يحتوي جلسة، احذف رسالته من المحادثة وأبطل تلك الجلسة عند الحاجة."
                ),
            )
            return True

        if not self._chat_is_private(message):
            await self.bot.reply_to(
                message,
                "Use the bot's private chat for this step."
                if en else "أكمل هذه الخطوة في المحادثة الخاصة مع البوت.",
            )
            return True
        if pending_session <= self._now():
            self.pending_sessions.pop(user_id, None)
            await self.bot.reply_to(
                message,
                "The session prompt expired; open the private section to try again."
                if en else "انتهت مهلة إدخال الجلسة؛ افتح القسم الخاص للمحاولة مجددًا.",
            )
            return True
        if user_id in self.verifying_users:
            await self.bot.reply_to(
                message,
                "Verification is already running."
                if en else "يجري التحقق من الجلسة بالفعل.",
            )
            return True

        file_name = str(getattr(document, "file_name", "") or "").lower()
        mime_type = str(getattr(document, "mime_type", "") or "").lower()
        supported = file_name.endswith((".txt", ".json")) or mime_type in {
            "text/plain", "application/json", "text/json", "application/octet-stream"
        }
        if not supported:
            await self.bot.reply_to(
                message,
                "Send a .txt or .json export, or paste its contents as text."
                if en else "أرسل تصديرًا بامتداد .txt أو .json، أو الصق محتواه كنص.",
            )
            return True
        try:
            declared_size = int(getattr(document, "file_size", 0) or 0)
        except (TypeError, ValueError):
            declared_size = 0
        if declared_size > MAX_SESSION_FILE_BYTES:
            await self.bot.reply_to(
                message,
                "The export is too large; use a text or JSON file under 100 KB."
                if en else "حجم التصدير أكبر من المسموح؛ أرسل ملفًا نصيًا أو JSON أقل من 100 كيلوبايت.",
            )
            return True

        try:
            file_info = await self.bot.get_file(getattr(document, "file_id", None))
            payload = await self.bot.download_file(getattr(file_info, "file_path", None))
            if isinstance(payload, str):
                payload = payload.encode("utf-8")
            payload = bytes(payload or b"")
            if not payload or len(payload) > MAX_SESSION_FILE_BYTES:
                raise ValueError("invalid_size")
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            await self.bot.reply_to(
                message,
                "The file must be UTF-8 text; export it again as .txt or .json."
                if en else "يجب أن يكون الملف نصًا بترميز UTF-8؛ أعد تصديره بصيغة .txt أو .json.",
            )
            return True
        except Exception:
            await self.bot.reply_to(
                message,
                "Could not read that export. Nothing was verified or changed."
                if en else "تعذر قراءة التصدير؛ لم يتم التحقق من الجلسة أو تغيير أي شيء.",
            )
            return True

        return await self.handle_message(message, text)

    async def offer_video_actions(self, message, text):
        user = getattr(message, "from_user", None)
        user_id = self._user_id(user)
        if (
            user_id is None
            or not self._chat_is_private(message)
            or user_id not in self.user_sessions
            or user_id in self.active_tasks
        ):
            return False
        video_ids = extract_video_ids_from_text(text, limit=MAX_DIRECT_VIDEO_IDS)
        if not video_ids:
            return False
        language = self.user_language(user)
        self.user_languages[user_id] = language
        self._touch_session(user_id)
        en = language == "en"
        token = self._short_token()
        self.direct_actions[token] = {
            "user_id": user_id,
            "chat_id": message.chat.id,
            "video_ids": video_ids,
            "expires_at": self._now() + PENDING_ACTION_TTL_SECONDS,
        }
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        for mode, label in (
            ("likes", "Remove likes" if en else "إزالة الإعجابات"),
            ("reposts", "Remove reposts" if en else "إزالة إعادة النشر"),
        ):
            markup.add(
                self.types.InlineKeyboardButton(
                    label,
                    callback_data=f"private:direct:{mode}:{token}",
                )
            )
        await self.bot.reply_to(
            message,
            (
                f"Found {len(video_ids)} video ID(s). Choose an action; you will confirm it before anything is changed."
                if en else f"تعرّف البوت على {len(video_ids)} رقم فيديو. اختر الإجراء؛ سيظهر تأكيد قبل إجراء أي تغيير."
            ),
            reply_markup=markup,
        )
        return True

    async def _try_delete_message(self, chat_id, message_id):
        if chat_id is None or message_id is None:
            return False
        try:
            await self.bot.delete_message(chat_id, message_id)
            return True
        except Exception:
            return False

    @staticmethod
    def _deletion_failure_message(reason, en):
        reason = str(reason or "request_failed")
        api_code = reason.removeprefix("api_code_")
        if reason.startswith("api_code_") and api_code.isascii() and api_code.isdecimal() and len(api_code) <= 8:
            return (
                f"TikTok returned API code {api_code}; removal was not confirmed. Check the repost in TikTok before retrying."
                if en else f"أعاد TikTok رمز API `{api_code}` ولم يؤكد الإزالة. تحقق من إعادة النشر في TikTok قبل تكرار المحاولة."
            )
        http_code = reason.removeprefix("http_")
        if reason.startswith("http_") and http_code.isascii() and http_code.isdecimal():
            if http_code == "429":
                return (
                    "TikTok rate-limited the request (HTTP 429); wait and check the repost before retrying."
                    if en else "حدّد TikTok الطلب (HTTP 429)؛ انتظر قليلًا وتحقق من إعادة النشر قبل المحاولة مجددًا."
                )
            return (
                f"TikTok returned HTTP {http_code}; removal was not confirmed. Check the repost before retrying."
                if en else f"أعاد TikTok حالة HTTP {http_code} ولم يؤكد الإزالة. تحقق من إعادة النشر قبل تكرار المحاولة."
            )
        if reason == "timeout":
            return (
                "The TikTok request timed out; removal is unconfirmed. Check the repost before retrying."
                if en else "انتهت مهلة طلب TikTok؛ لم يتأكد الحذف. تحقق من إعادة النشر قبل تكرار المحاولة."
            )
        if reason == "network_error":
            return (
                "A network error prevented confirmation; check the repost before retrying."
                if en else "منع خطأ في الشبكة تأكيد العملية؛ تحقق من إعادة النشر قبل تكرار المحاولة."
            )
        if reason == "invalid_response":
            return (
                "TikTok returned an unreadable response; removal is unconfirmed. Check before retrying."
                if en else "تعذرت قراءة استجابة TikTok؛ لم يتأكد الحذف. تحقق من النتيجة قبل تكرار المحاولة."
            )
        return (
            "TikTok did not confirm the removal. Check the repost in TikTok before retrying."
            if en else "لم يؤكد TikTok نجاح الإزالة. تحقق من إعادة النشر في TikTok قبل تكرار المحاولة."
        )

    async def _run_cleanup(self, user_id, chat_id, mode, target_count, stop_event, direct_ids=None):
        session = self.user_sessions.get(user_id)
        if not session:
            return
        manager = session["manager"]
        info = session["info"]
        en = self.user_languages.get(user_id, "ar") == "en"
        label = "likes" if mode == "likes" else "reposts"
        title = ("likes" if mode == "likes" else "reposts") if en else ("الإعجابات" if mode == "likes" else "إعادة النشر")
        status = None
        deleted = 0
        failed = 0
        failure_reason = ""
        no_list = False
        try:
            status = await self.bot.send_message(
                chat_id=chat_id,
                text=(f"Removing up to {target_count} {label}…" if en else f"جارٍ حذف ما يصل إلى {target_count} من {title}…"),
                reply_markup=self._stop_keyboard(en),
            )
            if direct_ids is None:
                uid = info.get("uid", "")
                username = info.get("username", "")
                sec_uid = await asyncio.to_thread(manager.get_sec_uid, uid, username)
                cursor = 0
                seen = set()
                while deleted < target_count and not stop_event.is_set():
                    batch = await asyncio.to_thread(
                        manager.fetch_videos,
                        uid,
                        mode,
                        count=min(30, target_count - deleted),
                        cursor=cursor,
                        sec_uid=sec_uid,
                    )
                    video_ids = [item for item in batch.get("ids", []) if item not in seen]
                    if not video_ids:
                        no_list = deleted == 0
                        break
                    for video_id in video_ids:
                        if stop_event.is_set() or deleted >= target_count:
                            break
                        seen.add(video_id)
                        succeeded, reason = await asyncio.to_thread(
                            manager.remove_video, video_id, mode
                        )
                        if succeeded:
                            deleted += 1
                        else:
                            failed += 1
                            if not failure_reason:
                                failure_reason = reason
                        if deleted and (deleted % 3 == 0 or deleted >= target_count):
                            await self._edit_progress(
                                status,
                                chat_id,
                                f"Removed {deleted}/{target_count} {label}." if en else f"تم حذف {deleted} من {target_count} من {title}.",
                                self._stop_keyboard(en) if not stop_event.is_set() else None,
                            )
                        if deleted < target_count and not stop_event.is_set():
                            await asyncio.sleep(0.7)
                    if deleted >= target_count or not batch.get("has_more"):
                        break
                    try:
                        next_cursor = int(batch.get("cursor", cursor))
                    except (TypeError, ValueError):
                        next_cursor = cursor
                    if next_cursor == cursor:
                        break
                    cursor = next_cursor
            else:
                for video_id in direct_ids:
                    if stop_event.is_set() or deleted >= target_count:
                        break
                    succeeded, reason = await asyncio.to_thread(
                        manager.remove_video, video_id, mode
                    )
                    if succeeded:
                        deleted += 1
                    else:
                        failed += 1
                        if not failure_reason:
                            failure_reason = reason
                    if deleted < target_count and not stop_event.is_set():
                        await asyncio.sleep(0.7)

            if stop_event.is_set():
                summary = (
                    f"Stopped. Removed {deleted}; failed {failed}."
                    if en else f"تم إيقاف العملية. المحذوف: {deleted}؛ تعذر: {failed}."
                )
            elif no_list:
                summary = (
                    "TikTok did not return a usable list. Nothing was removed."
                    if en else "لم يُرجع TikTok قائمة قابلة للاستخدام؛ لم يُحذف شيء."
                )
            else:
                summary = (
                    f"Finished. Removed {deleted}; failed {failed}."
                    if en else f"انتهت العملية. المحذوف: {deleted}؛ تعذر: {failed}."
                )
            if failed:
                summary += "\n" + self._deletion_failure_message(failure_reason, en)
            if status:
                markup = self._menu_keyboard(user_id, "en" if en else "ar") if user_id in self.user_sessions else None
                await self._edit_progress(status, chat_id, summary, markup)
        except Exception:
            if status:
                try:
                    await self._edit_progress(
                        status,
                        chat_id,
                        "The operation stopped after an error; check TikTok before retrying."
                        if en else "توقفت العملية بعد تعذر غير متوقع؛ تحقق من TikTok قبل إعادة المحاولة.",
                        None,
                    )
                except Exception:
                    pass
        finally:
            if self.active_tasks.get(user_id) is asyncio.current_task():
                self.active_tasks.pop(user_id, None)
            self.stop_events.pop(user_id, None)
            current = self.user_sessions.get(user_id)
            if not current or current.get("manager") is not manager:
                manager.close()
            else:
                self._touch_session(user_id)

    def _stop_keyboard(self, en):
        markup = self.types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            self.types.InlineKeyboardButton(
                "Stop operation" if en else "إيقاف العملية",
                callback_data="private:stop",
            )
        )
        return markup

    async def _edit_progress(self, status, chat_id, text, reply_markup):
        if not status:
            return
        try:
            await self.bot.edit_message_text(
                chat_id=chat_id,
                message_id=status.message_id,
                text=text,
                reply_markup=reply_markup,
            )
        except Exception:
            pass
