import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update

from app.config import settings
from app.messages import process_message
from app.models import Rider, TelegramDriverSession, TelegramLinkCode
from app.policy_engine import to_ist
from app.telegram_client import TelegramClient

logger = logging.getLogger(__name__)


class TelegramService:
    def __init__(self, client=None):
        self.client = client or TelegramClient(settings.TELEGRAM_BOT_TOKEN)
        self._tasks = []
        self._pending_languages = {}
        self.polling_started_at = None
        self.last_successful_poll_at = None
        self.consecutive_poll_failures = 0

    @property
    def is_configured(self):
        return self.client.is_configured

    async def handle_update(self, update_data, session_factory):
        callback = update_data.get("callback_query")
        message = callback.get("message", {}) if callback else update_data.get("message", {})
        chat = message.get("chat", {})
        sender = (callback or message).get("from", {})
        if chat.get("type") != "private" or chat.get("id") != sender.get("id"):
            return

        chat_id = str(chat["id"])
        if callback:
            await self.client.answer_callback_query(callback["id"])
            lang = {"lang_en": "en", "lang_hi": "hi"}.get(callback.get("data"))
            if lang:
                await self._choose_language(session_factory, chat_id, lang)
            return

        raw_text = message.get("text", "").strip()
        if not raw_text:
            return
        command, _, argument = raw_text.partition(" ")
        command = command.split("@", 1)[0].lower()
        if command in ("/start", "/language", "/lang"):
            await self.client.send_language_menu(chat_id)
            return

        now = datetime.now(timezone.utc)
        async with session_factory() as db:
            session = await db.get(TelegramDriverSession, chat_id)
            lang = session.preferred_language if session else self._pending_languages.get(chat_id, "hi")
            if command == "/logout" or (command == "/switch" and settings.DEMO_MODE):
                if session is not None:
                    await db.delete(session)
                await db.commit()
                self._remember_language(chat_id, lang)
                notice = (
                    "You are logged out."
                    if lang == "en" else "Aap logout ho gaye hain."
                )
                await self.client.send_message(
                    chat_id=chat_id, text=f"{notice}\n\n{self._link_instructions(lang)}",
                )
                return
            if raw_text.startswith("/") and command != "/link":
                notice = (
                    "Command unavailable. Send /start for help."
                    if lang == "en" else "Yeh command uplabdh nahi hai. Madad ke liye /start bhejiye."
                )
                await self.client.send_message(chat_id=chat_id, text=notice)
                return
            linked = session is not None and (settings.DEMO_MODE or session.verified_identity)

            if command == "/link" or not linked:
                rider = await self._find_rider_to_link(db, command, argument, raw_text, now)
                if rider is None:
                    await self.client.send_message(chat_id=chat_id, text=self._link_instructions(lang))
                    return
                if session is None:
                    session = TelegramDriverSession(chat_id=chat_id, created_at=now)
                    db.add(session)
                session.rider_id = rider.rider_id
                session.phone_number = rider.phone_number or ""
                session.preferred_language = lang
                session.verified_identity = command == "/link"
                if session.verified_identity:
                    await db.execute(update(TelegramDriverSession).where(
                        TelegramDriverSession.rider_id == rider.rider_id,
                        TelegramDriverSession.chat_id != chat_id,
                        TelegramDriverSession.verified_identity.is_(True),
                    ).values(verified_identity=False, status="closed"))
                session.status = "active"
                session.last_active_at = now
                await db.commit()
                self._pending_languages.pop(chat_id, None)
                welcome = (
                    f"Account linked. Hello {rider.name}! Rider ID: {rider.rider_id}."
                    if lang == "en" else f"Account link ho gaya. Namaste {rider.name}! Rider ID: {rider.rider_id}."
                )
                if settings.DEMO_MODE:
                    welcome += (
                        "\nSend /switch to change accounts."
                        if lang == "en" else "\nAccount badalne ke liye /switch bhejiye."
                    )
                welcome += (
                    "\nSend /logout to sign out."
                    if lang == "en" else "\nLogout ke liye /logout bhejiye."
                )
                await self.client.send_message(chat_id=chat_id, text=welcome)
                return

            rider_id = session.rider_id
            expired = (now - to_ist(session.last_active_at)).total_seconds() >= settings.TELEGRAM_SESSION_TIMEOUT_SECONDS
            if session.status != "active" or expired:
                if raw_text.lower() not in ("hi", "hello", "namaste"):
                    notice = (
                        "Send Hi to reopen your session." if lang == "en"
                        else "Session dobara kholne ke liye Hi bhejiye."
                    )
                    await self.client.send_message(chat_id=chat_id, text=notice)
                    return
                session.status = "active"
                session.last_active_at = now
                await db.commit()
                notice = "Session reopened. How can I help?" if lang == "en" else "Session khul gaya. Kaise madad karun?"
                await self.client.send_message(chat_id=chat_id, text=notice)
                return
            session.last_active_at = now
            await db.commit()

        message_id = f"tg:{chat_id}:{message['message_id']}"
        received_at = datetime.fromtimestamp(message["date"], timezone.utc)
        if settings.DEMO_MODE and settings.TELEGRAM_REFERENCE_DATE:
            received_at = datetime.fromisoformat(settings.TELEGRAM_REFERENCE_DATE)
        async with session_factory() as db:
            reply = await process_message(
                db, message_id=message_id, rider_id=rider_id, text=raw_text,
                received_at=received_at, language=lang, conversation_id=f"telegram:{chat_id}",
            )
        if await self.client.send_message(chat_id=chat_id, text=reply[:4096]) is None:
            raise RuntimeError("Telegram did not accept the reply")

    async def _choose_language(self, session_factory, chat_id, lang):
        async with session_factory() as db:
            session = await db.get(TelegramDriverSession, chat_id)
            if session:
                session.preferred_language = lang
                await db.commit()
            else:
                self._remember_language(chat_id, lang)

        if session and (settings.DEMO_MODE or session.verified_identity):
            prompt = "Language set to English." if lang == "en" else "Bhasha Hindi / Hinglish set ho gayi hai."
        else:
            prompt = self._link_instructions(lang)
        await self.client.send_message(chat_id=chat_id, text=prompt)

    def _remember_language(self, chat_id, lang):
        if len(self._pending_languages) >= 1024:
            self._pending_languages.pop(next(iter(self._pending_languages)))
        self._pending_languages[chat_id] = lang

    @staticmethod
    def _link_instructions(lang):
        if settings.DEMO_MODE:
            return (
                "Please enter your registered mobile number."
                if lang == "en" else "Kripya apna registered mobile number enter kijiye."
            )
        return (
            "Send /link followed by a fresh one-time code from your signed-in QuickDrop account. Send /logout to sign out."
            if lang == "en" else "Apne QuickDrop account ka naya one-time code /link ke saath bhejiye. Logout ke liye /logout bhejiye."
        )

    @staticmethod
    async def _find_rider_to_link(db, command, argument, raw_text, now):
        if command == "/link":
            if not re.fullmatch(r"[A-Za-z0-9_-]{32}", argument):
                return None
            consumed = await db.execute(delete(TelegramLinkCode).where(
                TelegramLinkCode.code_hash == hashlib.sha256(argument.encode()).hexdigest(),
                TelegramLinkCode.expires_at > now,
            ).returning(TelegramLinkCode.rider_id))
            rider_id = consumed.scalar_one_or_none()
            return await db.get(Rider, rider_id) if rider_id else None
        if not settings.DEMO_MODE:
            return None
        phone = re.sub(r"[^0-9]", "", raw_text)
        if phone.startswith("91") and len(phone) == 12:
            phone = phone[2:]
        if len(phone) == 10:
            return await db.scalar(select(Rider).where(Rider.phone_number == phone).limit(1))
        return None

    async def auto_close_sessions(self, session_factory):
        while True:
            await asyncio.sleep(15)
            try:
                timeout = settings.TELEGRAM_SESSION_TIMEOUT_SECONDS
                async with session_factory() as db, db.begin():
                    closed = await db.execute(update(TelegramDriverSession).where(
                        TelegramDriverSession.status == "active",
                        TelegramDriverSession.last_active_at < datetime.now(timezone.utc) - timedelta(seconds=timeout),
                    ).values(status="closed").returning(
                        TelegramDriverSession.chat_id, TelegramDriverSession.preferred_language,
                        TelegramDriverSession.verified_identity,
                    ))
                    sessions = closed.all()
                for chat_id, lang, verified in sessions:
                    if verified or settings.DEMO_MODE:
                        notice = (
                            f"Your session closed after {timeout} seconds of inactivity. Send Hi to reconnect."
                            if lang == "en" else f"{timeout} seconds ki inactivity ke baad session band ho gaya. Dobara Hi bhejiye."
                        )
                        await self.client.send_message(chat_id=chat_id, text=notice)
            except Exception:
                logger.exception("Telegram inactivity monitor failed")

    async def start_polling(self, session_factory):
        offset = None
        while True:
            try:
                updates = await self.client.get_updates(offset=offset, timeout=20)
                for item in updates:
                    await self.handle_update(item, session_factory)
                    offset = item["update_id"] + 1
                self.last_successful_poll_at = datetime.now(timezone.utc)
                self.consecutive_poll_failures = 0
            except Exception:
                self.consecutive_poll_failures += 1
                logger.exception("Telegram update processing failed")
                await asyncio.sleep(3)

    def start_background_tasks(self, session_factory):
        if self.is_configured:
            self.polling_started_at = datetime.now(timezone.utc)
            self.last_successful_poll_at = None
            self.consecutive_poll_failures = 0
            self._tasks = [
                asyncio.create_task(self.start_polling(session_factory)),
                asyncio.create_task(self.auto_close_sessions(session_factory)),
            ]

    async def stop(self):
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.polling_started_at = None
        await self.client.close()


telegram_service = TelegramService()
