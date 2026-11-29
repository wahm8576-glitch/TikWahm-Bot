"""Private Telegram UI for temporary TikTok account cleanup actions.

All callback handlers are registered on the existing TikWahm bot instance.
No separate bot token, polling loop, database write, or persistent session store
is used here.
"""

import asyncio
import secrets
import threading
import time

from private_actions import TikTokManager, extract_video_ids_from_text, parse_auth_input


SESSION_INPUT_TTL_SECONDS = 10 * 60
PENDING_ACTION_TTL_SECONDS = 10 * 60
SESSION_IDLE_TTL_SECONDS = 60 * 60
MAX_SESSION_FILE_BYTES = 100_000
MAX_DELETE_COUNT = 100
MAX_DIRECT_VIDEO_IDS = 10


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
        self.confirmations = {}
        self.direct_actions = {}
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

    async def send_menu(self, chat_id, user, reply_to_message_id=None, language=None):
        language = language or self.user_language(user)
        en = language == "en"
        user_id = self._user_id(user)
        self.user_languages[user_id] = language
        session = self._touch_session(user_id)
        if session:
            username = session.get("info", {}).get("username") or ""
            account_text = (
                f"@{username}" if username else ("connected account" if en else "الحساب المرتبط")
            )
            text = (
                f"Private account tools\nConnected: {account_text}\n\n"
                "The session stays in this bot process's memory only. Choose a cleanup action, "
                "or log out to clear it."
                if en
                else f"أدوات الحساب في القسم الخاص\nالحساب المرتبط: {account_text}\n\n"
                "تظل الجلسة في ذاكرة عملية البوت فقط. اختر إجراء التنظيف أو سجّل الخروج لمسحها."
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
            mode = "likes" if data == "private:likes" else "reposts"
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
                    else f"كم إعجابًا/عملية إعادة نشر حديثة تريد حذفها؟ أرسل رقمًا من 1 إلى {MAX_DELETE_COUNT}. "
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

        if data == "private:logout":
            session = self.user_sessions.pop(user_id, None)
            self._cancel_expiry(user_id)
            self.pending_sessions.pop(user_id, None)
            self.pending_counts.pop(user_id, None)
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
            action = self.confirmations.pop(token, None)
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
            if user_id not in self.user_sessions:
                await self.bot.answer_callback_query(
                    call.id,
                    text="The session is no longer available." if en else "لم تعد الجلسة متاحة.",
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
        for mapping in (self.confirmations, self.direct_actions):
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
        if pending_session is None and pending_count is None:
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
                        f"Session verified for @{info.get('username') or 'TikTok account'}. "
                        "Only the account name is shown here; no email or phone number is requested."
                        if en else f"تم التحقق من جلسة @{info.get('username') or 'حساب TikTok'}. "
                        "نعرض اسم الحساب فقط؛ لا نطلب البريد أو رقم الهاتف."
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
