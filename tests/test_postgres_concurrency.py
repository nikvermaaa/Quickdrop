"""Exercise the request paths with real PostgreSQL row locks."""

import asyncio
import os
from datetime import date, datetime, timezone
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config import settings
from app.database import get_db
from app.main import app
from app.models import AutoSettlement, Base, OpsItem, ProcessedMessage, Rider
from app.policy_engine import DisputeAuditResult

POSTGRES_URL = os.getenv("QUICKDROP_TEST_POSTGRES_URL")
RECEIVED_AT = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)


@skipUnless(POSTGRES_URL, "Set QUICKDROP_TEST_POSTGRES_URL to run PostgreSQL concurrency tests")
class TestPostgresConcurrency(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.schema = f"quickdrop_test_{uuid4().hex}"
        self.engine = create_async_engine(
            POSTGRES_URL,
            connect_args={"server_settings": {
                "search_path": self.schema,
                "application_name": self.schema,
                "statement_timeout": "10000",
            }},
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.execute(CreateSchema(self.schema))
        self.addAsyncCleanup(self.drop_schema)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        async with self.sessions.begin() as db:
            db.add(Rider(
                rider_id="R001", name="Test Rider", city="Test City", joined_on=date(2025, 1, 1),
            ))
        configuration = patch.multiple(settings, DEMO_MODE=True, LLM_PROVIDER="offline")
        configuration.start()
        self.addCleanup(configuration.stop)

        async def use_test_db():
            async with self.sessions() as db:
                yield db

        app.dependency_overrides[get_db] = use_test_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://quickdrop.test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def drop_schema(self):
        async with self.engine.begin() as conn:
            await conn.execute(DropSchema(self.schema, cascade=True))

    async def wait_for_waiting_update(self, table, minimum=1):
        # Observe the competing statement in PostgreSQL while the first request holds the lock.
        async with asyncio.timeout(5), self.engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            while not await conn.scalar(text("""
                SELECT count(*) >= :minimum FROM pg_stat_activity
                WHERE application_name = :application_name
                  AND wait_event_type = 'Lock'
                  AND query LIKE :statement
            """), {"application_name": self.schema, "statement": f"UPDATE {table} SET %", "minimum": minimum}):
                await asyncio.sleep(0.025)

    async def test_duplicate_delivery_waits_for_rider_lock_and_creates_one_payout(self):
        audit_started = asyncio.Event()
        release_audit = asyncio.Event()

        async def audit_at_lock(**kwargs):
            audit_started.set()
            await release_audit.wait()
            return [DisputeAuditResult(
                "unpaid_trip", 40, date(2026, 9, 18), "T100001", "Test trip difference",
            )]

        payload = {
            "message_id": "duplicate", "rider_id": "R001",
            "text": "My payout for 18 Sep is missing.", "received_at": RECEIVED_AT.isoformat(),
        }
        audit = AsyncMock(side_effect=audit_at_lock)
        provider = AsyncMock(return_value={"payout_id": "test"})
        with (
            patch("app.agent.audit_rider_account", audit),
            patch("app.settlements.payswift_client.create_payout", provider),
        ):
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                first = group.create_task(self.client.post("/messages", json=payload))
                try:
                    await audit_started.wait()
                    duplicate = group.create_task(self.client.post("/messages", json=payload))
                    await self.wait_for_waiting_update("riders")
                finally:
                    release_audit.set()

        self.assertEqual(first.result().status_code, 200)
        self.assertEqual(duplicate.result().status_code, 200)
        audit.assert_awaited_once()
        provider.assert_awaited_once()
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(ProcessedMessage)), 1)
            self.assertEqual(await db.scalar(select(AutoSettlement.status)), "paid")

    async def seed_approval_case(self):
        async with self.sessions.begin() as db:
            db.add(OpsItem(
                id="test-case", rider_id="R001", type="approval", amount=40,
                reason="Concurrency fixture", status="pending", created_at=RECEIVED_AT,
            ))

    async def test_rejection_cannot_reverse_in_flight_approval(self):
        await self.seed_approval_case()
        provider_started = asyncio.Event()
        release_provider = asyncio.Event()

        async def confirm_at_lock(**kwargs):
            provider_started.set()
            await release_provider.wait()
            return {"payout_id": "test"}

        provider = AsyncMock(side_effect=confirm_at_lock)
        with patch("app.main.payswift_client.create_payout", provider):
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                approval = group.create_task(self.client.post("/ops/test-case/approve"))
                try:
                    await provider_started.wait()
                    duplicate_approval = group.create_task(self.client.post("/ops/test-case/approve"))
                    await self.wait_for_waiting_update("ops_items")
                    rejection = await self.client.post("/ops/test-case/reject")
                    self.assertEqual(rejection.status_code, 409)
                finally:
                    release_provider.set()

        self.assertEqual(approval.result().json()["status"], "approved")
        self.assertEqual(duplicate_approval.result().json()["status"], "approved")
        provider.assert_awaited_once()
        async with self.sessions() as db:
            item = await db.get(OpsItem, "test-case")
            self.assertEqual(item.status, "approved")
            self.assertIsNotNone(item.processing_started_at)

    async def test_simultaneous_approval_and_rejection_have_one_winner(self):
        await self.seed_approval_case()
        provider = AsyncMock(return_value={"payout_id": "test"})
        with patch("app.main.payswift_client.create_payout", provider):
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                async with self.sessions() as db, db.begin():
                    await db.scalar(select(OpsItem).where(OpsItem.id == "test-case").with_for_update())
                    approval = group.create_task(self.client.post("/ops/test-case/approve"))
                    rejection = group.create_task(self.client.post("/ops/test-case/reject"))
                    await self.wait_for_waiting_update("ops_items", minimum=2)

        approved = approval.result()
        rejected = rejection.result()
        self.assertEqual({approved.status_code, rejected.status_code}, {200, 409})
        await_count = 1 if approved.status_code == 200 else 0
        self.assertEqual(provider.await_count, await_count)
        async with self.sessions() as db:
            item = await db.get(OpsItem, "test-case")
            self.assertEqual(item.status, "approved" if await_count else "rejected")
