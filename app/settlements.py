"""Durable dispute decisions and payment confirmation."""

import hashlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update

from app.config import settings
from app.models import AutoSettlement, DisputeClaim, OpsItem, ProcessedMessage, TraceStep
from app.payswift_client import payswift_client
from app.policy_engine import to_ist_date

AUTO_PAY_CAP = 200
RETRY_DELAY = timedelta(seconds=30)


async def plan_settlements(db, rider_id, message_id, received_at, results, language):
    """Reserve claims under the rider lock before making any external payment."""
    business_date = to_ist_date(received_at if settings.DEMO_MODE else datetime.now(timezone.utc))
    day_has_auto_payment = await db.scalar(
        select(AutoSettlement.message_id).where(
            AutoSettlement.rider_id == rider_id, AutoSettlement.business_date == business_date
        )
    )

    findings = {}
    for result in results:
        category = (
            "trip_fare" if result.item_type in ("underpaid_trip", "unpaid_trip", "surge")
            else result.item_type
        )
        identity = f"{rider_id}:{result.date_ref}:{result.trip_id or ''}:{category}"
        findings[hashlib.sha256(identity.encode()).hexdigest()] = result

    existing = set(await db.scalars(select(DisputeClaim.key).where(DisputeClaim.key.in_(findings))))
    groups = defaultdict(list)
    for key, result in findings.items():
        if key not in existing:
            groups[result.date_ref].append((key, result))

    english = language == "en"
    if not groups:
        return (
            "These discrepancies have already been recorded. Please ask for a status update."
            if english else "Yeh discrepancies pehle hi record ho chuki hain. Aap status pooch sakte hain."
        )

    pending_lines = []
    confirmed_lines = []
    settlement = None
    for day, group in sorted(groups.items()):
        amount = sum(result.amount for _, result in group)
        label = day.strftime("%d %b")
        details = " ".join(result.reason for _, result in group)
        if amount <= AUTO_PAY_CAP and not day_has_auto_payment and settlement is None:
            settlement = AutoSettlement(
                message_id=message_id,
                rider_id=rider_id,
                business_date=business_date,
                amount=amount,
                reference=f"Dispute settlement for {day}",
                payment_key=f"quickdrop-auto-{uuid4().hex}",
                next_attempt_at=datetime.now(timezone.utc),
                confirmed_reply="",
            )
            db.add(settlement)
            ops_item_id = None
            pending = f"{label}: {details} "
            pending_lines.append(pending + (
                f"The ₹{amount} payment is awaiting confirmation."
                if english else f"₹{amount} ke payment ki confirmation abhi baaki hai."
            ))
            confirmed_lines.append(pending + (
                f"₹{amount} was processed via PaySwift."
                if english else f"₹{amount} ka payment PaySwift pe process kar diya gaya hai."
            ))
        else:
            limit_reason = (
                f"Amount exceeds the ₹{AUTO_PAY_CAP} automatic payment limit."
                if amount > AUTO_PAY_CAP else "Daily automatic payment slot already reserved."
            )
            ops_item_id = f"ops-{uuid4().hex}"
            db.add(OpsItem(
                id=ops_item_id, rider_id=rider_id, type="approval", amount=amount,
                reason=f"{limit_reason} {details}", status="pending", created_at=received_at,
            ))
            line = f"{label}: {details} "
            line += (
                f"₹{amount} was sent to Ops for approval."
                if english else f"₹{amount} ops team ke approval ke liye bhej diya gaya hai."
            )
            pending_lines.append(line)
            confirmed_lines.append(line)

        db.add_all(
            DisputeClaim(key=key, rider_id=rider_id, ops_item_id=ops_item_id)
            for key, _ in group
        )

    if settlement is not None:
        settlement.confirmed_reply = "\n".join(confirmed_lines)
    return "\n".join(pending_lines)


async def confirm_auto_payment(db, message_id):
    """Serialize confirmation and reuse the persisted provider key after retries."""
    now = datetime.now(timezone.utc)
    async with db.begin():
        reserved = await db.execute(
            update(AutoSettlement)
            .where(
                AutoSettlement.message_id == message_id,
                AutoSettlement.status == "pending",
                AutoSettlement.next_attempt_at <= now,
            )
            .values(next_attempt_at=now + RETRY_DELAY)
            .returning(AutoSettlement)
        )
        settlement = reserved.scalar_one_or_none()
        if settlement is None:
            return

    result = await payswift_client.create_payout(
        rider_id=settlement.rider_id, amount=settlement.amount,
        reference=settlement.reference, idempotency_key=settlement.payment_key,
    )
    async with db.begin():
        if "error" not in result:
            await db.execute(
                update(AutoSettlement).where(
                    AutoSettlement.message_id == message_id,
                    AutoSettlement.status == "pending",
                ).values(status="paid")
            )
            await db.execute(
                update(ProcessedMessage).where(ProcessedMessage.message_id == message_id)
                .values(reply=settlement.confirmed_reply)
            )

        db.add(TraceStep(
            rider_id=settlement.rider_id, at=now, type="decision", name="payment_confirmation",
            input={"message_id": message_id, "amount": settlement.amount},
            output={"status": "pending" if "error" in result else "paid", "provider": result},
        ))
