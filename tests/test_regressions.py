import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.config import settings
from app.dispute_dates import explicit_dates
from app.llm import classify_intent_with_llm
from app.main import app
from app.messages import process_message, retry_pending_payments
from app.models import AutoSettlement, Base, DisputeClaim, OpsItem, PayoutLine, ProcessedMessage, Rider, TelegramDriverSession, Trip
from app.monitoring import OpsMonitor, read_monitoring
from app.policy_engine import DisputeAuditResult, audit_rider_account, to_ist
from app.telegram_service import TelegramService

UTC = timezone.utc
REFERENCE = datetime(2026, 9, 21, 12, tzinfo=UTC)


def finding(day, amount, trip_id):
    return DisputeAuditResult("unpaid_trip", amount, date(2026, 9, day), trip_id, f"Trip {trip_id}")


class TestRegressions(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(directory.name) / 'test.sqlite'}")
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions.begin() as db:
            db.add(Rider(rider_id="R001", name="Sample Rider", city="Sample City",
                         phone_number="9800000001", joined_on=date(2025, 1, 1)))
        setting_patch = patch.multiple(
            settings, DEMO_MODE=True, ENABLE_TEST_RESET=False, LLM_PROVIDER="offline",
            OPS_PASSWORD="local-test-password", OPS_USERNAME="ops", GATEWAY_TOKEN="local-test-gateway",
            OPS_ORIGIN="", TELEGRAM_REFERENCE_DATE="",
        )
        setting_patch.start()
        self.addCleanup(setting_patch.stop)

        async def use_test_db():
            async with self.sessions() as db:
                yield db

        app.dependency_overrides[database.get_db] = use_test_db
        self.addCleanup(app.dependency_overrides.clear)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://quickdrop.test")
        self.addAsyncCleanup(self.client.aclose)

    async def send_message(self, message_id):
        async with self.sessions() as db:
            return await process_message(
                db, message_id=message_id, rider_id="R001",
                text="My payout for 18 Sep is missing.", received_at=REFERENCE,
            )

    async def test_multiday_cap_all_dates_and_daily_limit(self):
        results = [finding(18, 250, "T100001"), finding(19, 40, "T100002"), finding(20, 30, "T100003")]
        provider = AsyncMock(return_value={"payout_id": "mock"})
        with (
            patch("app.agent.audit_rider_account", AsyncMock(side_effect=[results, [finding(21, 50, "T100004")]])),
            patch("app.settlements.payswift_client.create_payout", provider),
        ):
            reply = await self.send_message("multi")
            await self.send_message("later")
        provider.assert_awaited_once()
        self.assertEqual(provider.await_args.kwargs["amount"], 40)
        self.assertIn("₹250", reply)
        self.assertIn("₹30", reply)
        async with self.sessions() as db:
            self.assertEqual(set(await db.scalars(select(OpsItem.amount))), {250, 30, 50})

    async def test_failed_payment_retries_with_same_key_and_confirmed_reply(self):
        provider = AsyncMock(side_effect=[{"error": "timeout"}, {"payout_id": "mock"}])
        audit = AsyncMock(return_value=[finding(18, 40, "T100001")])
        with patch("app.agent.audit_rider_account", audit), patch("app.settlements.payswift_client.create_payout", provider):
            self.assertIn("confirmation", await self.send_message("retry"))
            self.assertNotIn("process kar diya", await self.send_message("retry"))
            async with self.sessions.begin() as db:
                await db.execute(update(AutoSettlement).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
            await retry_pending_payments(self.sessions)
            self.assertIn("process kar diya", await self.send_message("retry"))
            self.assertIn("pehle hi record", await self.send_message("new-message-same-claim"))
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(
            provider.await_args_list[0].kwargs["idempotency_key"],
            provider.await_args_list[1].kwargs["idempotency_key"],
        )

    async def test_concurrent_webhook_delivery_creates_one_payment(self):
        provider = AsyncMock(return_value={"payout_id": "mock"})
        audit = AsyncMock(return_value=[finding(18, 40, "T100001")])
        with patch("app.agent.audit_rider_account", audit), patch("app.settlements.payswift_client.create_payout", provider):
            await asyncio.gather(*(self.send_message("same-id") for _ in range(4)))
        audit.assert_awaited_once()
        provider.assert_awaited_once()
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(ProcessedMessage)), 1)

    async def test_scoped_audit_and_partial_incentive(self):
        day = date(2026, 9, 20)
        async with self.sessions.begin() as db:
            for n in range(12):
                tid = f"T{n:06d}"
                db.add(Trip(trip_id=tid, rider_id="R001", started_at=REFERENCE - timedelta(days=1),
                            status="completed", distance_km=2, surge_multiplier=1))
                db.add(PayoutLine(line_id=f"trip-{n}", rider_id="R001", payout_date=day,
                                  line_type="trip", trip_id=tid, amount=25))
            db.add(PayoutLine(line_id="incentive", rider_id="R001", payout_date=day,
                              line_type="daily_incentive", amount=100))
            db.add(PayoutLine(line_id="penalty", rider_id="R001", payout_date=day,
                              line_type="cancellation_penalty", trip_id="T000001", amount=-10))
        async with self.sessions() as db:
            results = await audit_rider_account(db, "R001", REFERENCE, filter_dates=[day])
            self.assertEqual(
                {item.item_type: item.amount for item in results},
                {"daily_incentive": 50, "duplicate_penalty": 10},
            )
            self.assertEqual(await audit_rider_account(db, "R001", REFERENCE, filter_trip_ids=["T000000"]), [])
            self.assertEqual(await audit_rider_account(db, "R001", REFERENCE + timedelta(days=9), filter_dates=[day]), [])

    async def test_live_access_and_ops_final_state(self):
        settings.DEMO_MODE = False
        self.assertEqual((await self.client.get("/ops")).status_code, 401)
        self.assertEqual((await self.client.get("/trace/R001")).status_code, 401)
        settings.ENABLE_TEST_RESET = True
        staff = ("ops", "local-test-password")
        self.assertEqual((await self.client.get("/ops", auth=staff)).status_code, 200)
        self.assertEqual((await self.client.post("/test/reset", auth=staff)).status_code, 404)
        body = {"rider_id": "R001", "text": "Hi", "message_id": "gateway-message"}
        self.assertEqual((await self.client.post("/messages", json=body)).status_code, 401)
        headers = {"Authorization": "Bearer local-test-gateway"}
        self.assertEqual((await self.client.post("/messages", json=body, headers=headers)).status_code, 200)
        async with self.sessions.begin() as db:
            db.add(OpsItem(id="case", rider_id="R001", type="approval", amount=40,
                           reason="Test fixture", status="pending", created_at=REFERENCE))
        self.assertEqual((await self.client.post("/ops/case/approve", auth=staff, headers={
            "Origin": "http://different-origin.test",
        })).status_code, 403)
        provider = AsyncMock(side_effect=[{"error": "timeout"}, {"payout_id": "mock"}])
        with patch("app.main.payswift_client.create_payout", provider), patch("app.main.telegram_service", Mock(is_configured=False)):
            self.assertEqual((await self.client.post("/ops/case/approve", auth=staff)).status_code, 502)
            self.assertEqual((await self.client.post("/ops/case/reject", auth=staff)).status_code, 409)
            self.assertEqual((await self.client.post("/ops/case/approve", auth=staff)).json()["status"], "approved")
            self.assertEqual((await self.client.post("/ops/case/reject", auth=staff)).status_code, 409)
        self.assertTrue(all(call.kwargs["idempotency_key"] == "ops_approval_case" for call in provider.await_args_list))

    async def test_readiness_requires_the_payment_provider(self):
        self.assertEqual((await self.client.get("/health")).status_code, 200)
        with patch("app.main.payswift_client.check_health", AsyncMock(side_effect=[False, True])):
            self.assertEqual((await self.client.get("/ready")).status_code, 503)
            self.assertEqual((await self.client.get("/ready")).status_code, 200)

    async def test_operational_alerts_use_queue_size_and_original_payment_age(self):
        now = datetime.now(UTC)
        older = now - timedelta(minutes=20)
        telegram = TelegramService(Mock(is_configured=True))
        telegram.polling_started_at = now - timedelta(minutes=4)
        async with self.sessions.begin() as db:
            db.add(ProcessedMessage(message_id="aged-payment", rider_id="R001", reply="Pending", created_at=older))
            db.add(AutoSettlement(
                message_id="aged-payment", rider_id="R001", business_date=now.date(),
                amount=40, payment_key="aged-key", reference="Test", confirmed_reply="Confirmed",
                status="pending", next_attempt_at=now + timedelta(seconds=30),
            ))
            for name, status, processing_started in (
                ("now-processing", "processing", now),
                ("aged-processing", "processing", older),
                ("legacy-processing", "processing", None),
                ("waiting-for-staff", "pending", None),
                ("resolved", "approved", older),
            ):
                db.add(OpsItem(
                    id=name, rider_id="R001", type="approval", amount=40, reason="Test",
                    status=status, created_at=older, processing_started_at=processing_started,
                ))

        with (
            patch("app.main.telegram_service", telegram),
            patch.multiple(settings, OPS_QUEUE_ALERT_COUNT=4, OPS_PAYOUT_ALERT_AGE_SECONDS=900,
                           OPS_TELEGRAM_ALERT_STALE_SECONDS=120),
        ):
            report = (await self.client.get("/ops/monitoring")).json()
            dashboard = await self.client.get("/ops")
            self.assertIn("Operational alerts", dashboard.text)
            self.assertEqual(set(report["alerts"]), {"aging_payouts", "ops_queue_backlog", "telegram_polling"})
            self.assertEqual(report["payouts"], {
                "automatic_pending": 1, "automatic_aged": 1, "ops_processing": 3, "ops_aged": 2,
            })
            self.assertEqual(report["ops_queue"]["open_items"], 4)
            settings.DEMO_MODE = False
            self.assertEqual((await self.client.get("/ops/monitoring")).status_code, 401)
            self.assertEqual((await self.client.get(
                "/ops/monitoring", auth=("ops", "local-test-password"),
            )).status_code, 200)

    async def test_operational_alert_logs_deduplicate_and_report_recovery(self):
        monitor = OpsMonitor()
        alerts = {"aging_payouts": "Waiting"}
        with self.assertLogs("uvicorn.error.quickdrop.monitoring") as output:
            monitor.publish(alerts)
            monitor.publish(alerts)
            monitor.publish({})
            monitor.publish(alerts)
        self.assertEqual(
            [line.split(" code=", 1)[0].rsplit(":", 1)[-1] for line in output.output],
            ["ops_alert_opened", "ops_alert_resolved", "ops_alert_opened"],
        )

    async def test_telegram_polling_alert_clears_after_successful_empty_poll(self):
        telegram = TelegramService(Mock(is_configured=True))
        telegram.polling_started_at = datetime.now(UTC)
        snapshots = []

        async def get_updates(**kwargs):
            async with self.sessions() as db:
                snapshots.append(await read_monitoring(db, telegram))
            if len(snapshots) <= 3:
                raise RuntimeError("Synthetic poll failure")
            if len(snapshots) == 4:
                return []
            raise asyncio.CancelledError

        telegram.client.get_updates = get_updates
        with (
            patch("app.telegram_service.asyncio.sleep", AsyncMock()),
            patch.object(settings, "OPS_TELEGRAM_ALERT_FAILURES", 3),
            self.assertLogs("app.telegram_service", "ERROR"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await telegram.start_polling(self.sessions)

        self.assertEqual(snapshots[0]["telegram"]["status"], "starting")
        self.assertIn("telegram_polling", snapshots[3]["alerts"])
        self.assertEqual(snapshots[-1]["telegram"]["status"], "healthy")
        self.assertNotIn("telegram_polling", snapshots[-1]["alerts"])

    async def test_demo_account_switch_uses_the_new_rider_and_preserves_records(self):
        async with self.sessions.begin() as db:
            db.add(Rider(
                rider_id="R002", name="Second Rider", city="Test City",
                phone_number="9800000002", joined_on=date(2025, 1, 1),
            ))
            db.add(ProcessedMessage(
                message_id="existing-rider-history", rider_id="R001", reply="Existing reply",
                created_at=datetime.now(UTC),
            ))
        telegram = TelegramService(Mock(send_message=AsyncMock(return_value={})))

        def message(text, number):
            return {"message": {
                "chat": {"type": "private", "id": 1}, "from": {"id": 1},
                "date": int(datetime.now(UTC).timestamp()), "message_id": number, "text": text,
            }}

        telegram._pending_languages["1"] = "en"
        await telegram.handle_update(message("9800000001", 1), self.sessions)
        await telegram.handle_update(message("/accounts", 2), self.sessions)
        listing = telegram.client.send_message.await_args.kwargs["text"]
        self.assertNotIn("9800000001", listing)
        self.assertNotIn("9800000002", listing)
        self.assertNotIn("Second Rider", listing)
        self.assertIn("Command unavailable", listing)
        await telegram.handle_update(message("/switch", 3), self.sessions)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(TelegramDriverSession, "1"))
            self.assertIsNotNone(await db.get(ProcessedMessage, "existing-rider-history"))
        await telegram.handle_update(message("9999999999", 4), self.sessions)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(TelegramDriverSession, "1"))
        await telegram.handle_update(message("+91 9800000002", 5), self.sessions)
        with patch("app.messages.agent_orchestrator.handle_message", AsyncMock(return_value="Reply")) as agent:
            await telegram.handle_update(message("Hello", 6), self.sessions)
        self.assertEqual(agent.await_args.kwargs["rider_id"], "R002")
        self.assertEqual(agent.await_args.kwargs["language"], "en")
        await telegram.handle_update(message("/logout", 7), self.sessions)
        await telegram.handle_update(message("Hi", 8), self.sessions)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(TelegramDriverSession, "1"))
        await telegram.handle_update(message("9800000001", 9), self.sessions)
        async with self.sessions() as db:
            self.assertEqual((await db.get(TelegramDriverSession, "1")).rider_id, "R001")

    async def test_telegram_live_link_reopen_language_and_deduplication(self):
        settings.DEMO_MODE = False
        settings.TELEGRAM_REFERENCE_DATE = "2026-09-21T12:00:00+05:30"
        telegram = TelegramService(Mock(send_message=AsyncMock(return_value={}), answer_callback_query=AsyncMock()))
        clock = datetime.now(UTC)

        def message(text, number, chat_id=1):
            return {"message": {
                "chat": {"type": "private", "id": chat_id}, "from": {"id": chat_id},
                "date": int(clock.timestamp()), "message_id": number, "text": text,
            }}

        await telegram.handle_update(message("9800000001", 1), self.sessions)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(TelegramDriverSession, "1"))
        await telegram.handle_update({"callback_query": {
            "id": "local", "from": {"id": 1}, "data": "lang_en",
            "message": {"chat": {"type": "private", "id": 1}},
        }}, self.sessions)
        response = await self.client.post(
            "/telegram/link", json={"rider_id": "R001"},
            headers={"Authorization": "Bearer local-test-gateway"},
        )
        self.assertEqual(response.status_code, 201)
        command = f"/link {response.json()['code']}"
        await telegram.handle_update(message(command, 2), self.sessions)
        self.assertNotIn("/switch", telegram.client.send_message.await_args.kwargs["text"])
        await telegram.handle_update(message("/switch", 20), self.sessions)
        with patch("app.messages.agent_orchestrator.handle_message", AsyncMock(return_value="Reply")):
            await telegram.handle_update(message("9800000002", 21), self.sessions)
        async with self.sessions() as db:
            self.assertEqual((await db.get(TelegramDriverSession, "1")).rider_id, "R001")
        await telegram.handle_update(message(command, 1, chat_id=2), self.sessions)
        async with self.sessions.begin() as db:
            bound = await db.get(TelegramDriverSession, "1")
            self.assertTrue(bound.verified_identity)
            self.assertEqual(bound.preferred_language, "en")
            self.assertIsNone(await db.get(TelegramDriverSession, "2"))
            bound.status = "closed"
        await telegram.handle_update(message("Hi", 3), self.sessions)
        self.assertIn("Session reopened", telegram.client.send_message.await_args.kwargs["text"])
        with patch("app.messages.agent_orchestrator.handle_message", AsyncMock(return_value="Reply")) as agent:
            await telegram.handle_update(message("Hello", 4), self.sessions)
            await telegram.handle_update(message("Hello", 4), self.sessions)
        agent.assert_awaited_once()
        self.assertEqual(agent.await_args.kwargs["language"], "en")
        self.assertEqual(agent.await_args.kwargs["received_at"], clock.replace(microsecond=0))
        await telegram.handle_update(message("/logout", 5), self.sessions)
        await telegram.handle_update(message("Hi", 6), self.sessions)
        await telegram.handle_update(message("9800000001", 7), self.sessions)
        await telegram.handle_update(message(command, 8), self.sessions)
        await telegram.handle_update(message("/accounts", 9), self.sessions)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(TelegramDriverSession, "1"))
        self.assertNotIn("9800000001", telegram.client.send_message.await_args.kwargs["text"])
        response = await self.client.post(
            "/telegram/link", json={"rider_id": "R001"},
            headers={"Authorization": "Bearer local-test-gateway"},
        )
        await telegram.handle_update(message(f"/link {response.json()['code']}", 10), self.sessions)
        async with self.sessions() as db:
            self.assertTrue((await db.get(TelegramDriverSession, "1")).verified_identity)

    async def test_legacy_database_can_upgrade_twice(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE telegram_driver_sessions")
            await conn.exec_driver_sql("DROP INDEX ix_riders_phone_number")
            await conn.exec_driver_sql("ALTER TABLE riders DROP COLUMN phone_number")
            await conn.exec_driver_sql("ALTER TABLE ops_items DROP COLUMN processing_started_at")
            await conn.exec_driver_sql(
                "CREATE TABLE telegram_driver_sessions (chat_id VARCHAR(64) PRIMARY KEY)"
            )
            await conn.exec_driver_sql("INSERT INTO telegram_driver_sessions (chat_id) VALUES ('old')")
        with patch.object(database, "engine", self.engine):
            await database.init_db()
            await database.init_db()
        async with self.sessions() as db:
            self.assertIsNone((await db.get(Rider, "R001")).phone_number)
            self.assertFalse(await db.scalar(select(TelegramDriverSession.verified_identity)))
            self.assertIsNone(await db.scalar(select(OpsItem.processing_started_at)))

    async def test_invalid_date_does_not_start_a_dispute(self):
        with patch("app.agent.audit_rider_account", AsyncMock()) as audit, self.subTest():
            async with self.sessions() as db:
                reply = await process_message(
                    db, message_id="invalid-date", rider_id="R001", text="payout missing 31 Feb",
                    received_at=REFERENCE, language="en",
                )
        audit.assert_not_awaited()
        self.assertIn("valid date", reply)

    async def test_telegram_acknowledgment_after_link_does_not_touch_an_unpaid_trip(self):
        telegram = TelegramService(Mock(send_message=AsyncMock(return_value={})))
        async with self.sessions.begin() as db:
            db.add(Trip(
                trip_id="T100001", rider_id="R001", started_at=datetime.now(UTC) - timedelta(days=1),
                status="completed", distance_km=5, surge_multiplier=1,
            ))

        def message(text, number):
            return {"message": {
                "chat": {"type": "private", "id": 1}, "from": {"id": 1},
                "date": int(datetime.now(UTC).timestamp()), "message_id": number, "text": text,
            }}

        with (
            patch("app.agent.audit_rider_account", AsyncMock(wraps=audit_rider_account)) as audit,
            patch("app.settlements.payswift_client.create_payout", AsyncMock()) as provider,
            patch("app.agent.classify_intent_with_llm", AsyncMock()) as classify,
        ):
            await telegram.handle_update(message("9800000001", 1), self.sessions)
            await telegram.handle_update(message("Okay", 2), self.sessions)
            self.assertEqual(telegram.client.send_message.await_args.kwargs["text"], "Theek hai.")
            await telegram.handle_update(message("Shukriya!", 3), self.sessions)
            self.assertEqual(telegram.client.send_message.await_args.kwargs["text"], "Koi baat nahi!")

        audit.assert_not_awaited()
        provider.assert_not_awaited()
        classify.assert_not_awaited()
        async with self.sessions() as db:
            for model in (DisputeClaim, AutoSettlement, OpsItem):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)

    async def test_reference_only_requires_a_recent_clarification_in_the_same_conversation(self):
        async def send(number, content, conversation_id="telegram:1", minutes=0):
            async with self.sessions() as db:
                return await process_message(
                    db, message_id=f"turn-{number}", rider_id="R001", text=content,
                    received_at=to_ist(REFERENCE + timedelta(minutes=minutes)),
                    language="en", conversation_id=conversation_id,
                )

        with patch("app.agent.audit_rider_account", AsyncMock(return_value=[])) as audit:
            await send(1, "18 Sep wala")
            await send(2, "I saw an accident this morning.")
            await send("check-only", "Could you check trip T100001?")
            await send("no-problem", "There's no issue with my payout for 18 Sep.")
            await send(3, "My daily incentive is missing.")
            await send(4, "18 Sep", conversation_id="telegram:2")
            await send(5, "My daily incentive is missing.")
            await send(6, "18 Sep", minutes=20)
            audit.assert_not_awaited()

            self.assertIn("Which date is the missing daily incentive", await send(7, "My daily incentive is missing.", minutes=21))
            await send(8, "18 Sep wala", minutes=22)

        audit.assert_awaited_once()
        self.assertEqual(audit.await_args.kwargs["filter_dates"], [date(2026, 9, 18)])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(OpsItem)), 0)

    async def test_mixed_script_shortfall_collects_a_matching_ride_and_ist_date_before_payment(self):
        started_at = datetime(2026, 9, 17, 19, 30, tzinfo=UTC)
        async with self.sessions.begin() as db:
            db.add_all([
                Trip(trip_id=trip_id, rider_id="R001", started_at=started_at,
                     status="completed", distance_km=2, surge_multiplier=1)
                for trip_id in ("T100001", "T100002")
            ])
            db.add(PayoutLine(line_id="partial", payout_date=date(2026, 9, 18), rider_id="R001",
                              line_type="trip", trip_id="T100001", amount=5))

        async def send(number, content, conversation_id="telegram:1"):
            async with self.sessions() as db:
                return await process_message(
                    db, message_id=f"shortfall-{number}", rider_id="R001", text=content,
                    received_at=REFERENCE + timedelta(minutes=number),
                    language="hi", conversation_id=conversation_id,
                )

        with (
            patch("app.agent.audit_rider_account", AsyncMock(wraps=audit_rider_account)) as audit,
            patch("app.settlements.payswift_client.create_payout", AsyncMock(return_value={"payout_id": "mock"})) as provider,
        ):
            initial = await send(1, "bhai mere बीस रुपए bache हुए")
            self.assertIn("Ride ya order ID", initial)
            self.assertIn("ride ki date", initial)
            self.assertIn("ride ki date", await send(2, "Ride ID is T100001"))
            self.assertIn("match nahi hua", await send(3, "Bhai ₹20 bache hain, 19 Sep ko, dobara check karo."))
            audit.assert_not_awaited()
            provider.assert_not_awaited()
            async with self.sessions() as db:
                for model in (DisputeClaim, AutoSettlement, OpsItem):
                    self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)

            self.assertIn("₹20", await send(4, "18 Sep"))
            self.assertIn("ride ki date", await send(5, "Bhai ₹20 bache hain. Order T100002."))
            self.assertIn("Date mil gayi", await send(6, "Bhai ₹20 bache hain, 18 Sep ko.", "telegram:2"))

        audit.assert_awaited_once()
        self.assertEqual(audit.await_args.kwargs["filter_trip_ids"], ["T100001"])
        self.assertEqual(audit.await_args.kwargs["filter_dates"], [date(2026, 9, 18)])
        provider.assert_awaited_once()
        self.assertEqual(provider.await_args.kwargs["amount"], 20)

    async def test_model_timeout_falls_back_and_classification_is_validated(self):
        model_settings = patch.multiple(
            settings, LLM_PROVIDER="groq", GROQ_API_KEY="test-not-a-live-key", GROQ_MODEL="test-model",
        )
        model_settings.start()
        self.addCleanup(model_settings.stop)

        async def stall(*args, **kwargs):
            await asyncio.sleep(10)

        with patch("app.llm.MODEL_TIMEOUT", 0.05), patch("httpx.AsyncClient.post", stall):
            self.assertIsNone(await asyncio.wait_for(classify_intent_with_llm("test"), timeout=1))
        with patch("app.llm.complete", AsyncMock(return_value=('[1, 2]', 'test-model'))):
            self.assertIsNone(await classify_intent_with_llm("test"))

    def test_calendar_dates_follow_reference_month(self):
        self.assertEqual(
            list(explicit_dates("5 Dec, 7th and 2026-11-29", date(2026, 12, 10))),
            [date(2026, 12, 5), date(2026, 12, 7), date(2026, 11, 29)],
        )
        self.assertEqual(list(explicit_dates("31 Dec", date(2027, 1, 1))), [date(2026, 12, 31)])
