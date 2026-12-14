"""Shared message entry point for the trusted API and Telegram."""

from datetime import datetime, timezone

from sqlalchemy import select, update

from app.agent import agent_orchestrator
from app.models import AutoSettlement, ProcessedMessage, Rider
from app.policy_engine import normalize_rider_id
from app.settlements import confirm_auto_payment


async def process_message(db, *, message_id, rider_id, text, received_at, language=None, conversation_id=None):
    rider_id = normalize_rider_id(rider_id.strip().upper())
    async with db.begin():
        # A write acquires the PostgreSQL rider lock and the SQLite writer lock.
        rider = await db.execute(
            update(Rider).where(Rider.rider_id == rider_id).values(rider_id=rider_id)
        )
        if not rider.rowcount:
            raise LookupError("Unknown rider")

        message = await db.get(ProcessedMessage, message_id)
        if message is not None and message.rider_id != rider_id:
            raise ValueError("Message ID is already in use")
        if message is None:
            reply = await agent_orchestrator.handle_message(
                session=db, message_id=message_id, rider_id=rider_id,
                text=text, received_at=received_at, language=language, conversation_id=conversation_id,
            )
            message = ProcessedMessage(
                message_id=message_id, rider_id=rider_id, reply=reply,
                created_at=datetime.now(timezone.utc),
            )
            db.add(message)

    await confirm_auto_payment(db, message_id)
    return await db.scalar(
        select(ProcessedMessage.reply).where(ProcessedMessage.message_id == message_id)
    )


async def retry_pending_payments(session_factory):
    async with session_factory() as db:
        ids = list(await db.scalars(
            select(AutoSettlement.message_id)
            .where(
                AutoSettlement.status == "pending",
                AutoSettlement.next_attempt_at <= datetime.now(timezone.utc),
            )
            .order_by(AutoSettlement.next_attempt_at)
            .limit(20)
        ))
    for message_id in ids:
        async with session_factory() as db:
            await confirm_auto_payment(db, message_id)
