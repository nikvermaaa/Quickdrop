import os
import asyncio
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import init_db, get_db, async_session
from app.models import AutoSettlement, DisputeClaim, OpsItem, ProcessedMessage, Rider, TelegramDriverSession, TelegramLinkCode, TraceStep
from app.seed import seed_data
from app.payswift_client import payswift_client
from app.auth import require_gateway, require_message_access, require_staff
from app.config import settings
from app.messages import process_message, retry_pending_payments
from app.monitoring import OPEN_OPS_STATUSES, OpsMonitor, read_monitoring
from app.policy_engine import normalize_rider_id
from app.telegram_service import telegram_service

logger = logging.getLogger(__name__)


async def reconcile_payments():
    while True:
        await asyncio.sleep(15)
        try:
            await retry_pending_payments(async_session)
        except Exception:
            logger.exception("Automatic payout reconciliation failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if settings.DEMO_MODE:
        async with async_session() as session:
            await seed_data(session)

    telegram_service.start_background_tasks(async_session)
    workers = (
        asyncio.create_task(reconcile_payments()),
        asyncio.create_task(OpsMonitor().run(async_session, telegram_service)),
    )
    try:
        yield
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await telegram_service.stop()

app = FastAPI(
    title="QuickDrop Rider Payout Dispute Desk",
    version="1.0.0",
    lifespan=lifespan,
)

app.mount(
    "/ops/assets",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static", "ops")),
    name="ops_assets",
)
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))

# --- Pydantic Schemas ---
class MessagePayload(BaseModel):
    message_id: str = Field(min_length=1, max_length=64)
    rider_id: str = Field(min_length=1, max_length=32)
    text: str = Field(min_length=1, max_length=4096)
    received_at: AwareDatetime | None = None

class MessageResponse(BaseModel):
    reply: str

class TelegramLinkPayload(BaseModel):
    rider_id: str = Field(min_length=1, max_length=32)

# --- Required Endpoints ---

@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.get("/ready")
async def readiness(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(503, "Database is unavailable") from None
    if not await payswift_client.check_health():
        raise HTTPException(503, "PaySwift is unavailable")
    return {"status": "ok"}


@app.post("/test/reset", dependencies=[Depends(require_staff)])
async def reset_test_state(rider_id: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    if not (settings.DEMO_MODE and settings.ENABLE_TEST_RESET):
        raise HTTPException(404, "Not found")
    for model in (AutoSettlement, DisputeClaim, ProcessedMessage, TraceStep, OpsItem):
        command = delete(model)
        if rider_id:
            command = command.where(model.rider_id == normalize_rider_id(rider_id.strip().upper()))
        await db.execute(command)
    await db.commit()
    return {"status": "ok"}


@app.post("/messages", response_model=MessageResponse, dependencies=[Depends(require_message_access)])
async def post_message(payload: MessagePayload, db: AsyncSession = Depends(get_db)):
    # The live gateway supplies authenticated identity. Date overrides are demo-only.
    received_at = (
        payload.received_at if settings.DEMO_MODE and payload.received_at
        else datetime.now(timezone.utc)
    )
    try:
        reply = await process_message(
            db, message_id=payload.message_id, rider_id=payload.rider_id,
            text=payload.text, received_at=received_at,
        )
    except LookupError:
        raise HTTPException(404, "Unknown rider") from None
    except (ValueError, IntegrityError):
        raise HTTPException(409, "Message ID is already in use") from None
    return MessageResponse(reply=reply)


@app.post("/telegram/link", status_code=201, dependencies=[Depends(require_gateway)])
async def issue_telegram_link(payload: TelegramLinkPayload, db: AsyncSession = Depends(get_db)):
    rider_id = normalize_rider_id(payload.rider_id.strip().upper())
    rider = await db.execute(update(Rider).where(Rider.rider_id == rider_id).values(rider_id=rider_id))
    if not rider.rowcount:
        raise HTTPException(404, "Unknown rider")
    code = secrets.token_urlsafe(24)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=10)
    await db.execute(delete(TelegramLinkCode).where(
        (TelegramLinkCode.rider_id == rider_id) | (TelegramLinkCode.expires_at < now)
    ))
    db.add(TelegramLinkCode(
        code_hash=hashlib.sha256(code.encode()).hexdigest(),
        rider_id=rider_id,
        expires_at=expires_at,
    ))
    await db.commit()
    return {"code": code, "expires_at": expires_at}


@app.get("/trace/{rider_id}", dependencies=[Depends(require_staff)])
async def get_rider_trace(rider_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(TraceStep)
        .where(TraceStep.rider_id == normalize_rider_id(rider_id.strip().upper()))
        .order_by(TraceStep.id.asc())
    )
    steps = result.scalars().all()
    return [
        {
            "at": step.at.isoformat() if step.at else datetime.now(timezone.utc).isoformat(),
            "type": step.type,
            "name": step.name,
            "input": step.input,
            "output": step.output,
        }
        for step in steps
    ]

@app.get("/ops/pending", dependencies=[Depends(require_staff)])
async def get_ops_pending(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(OpsItem)
        .where(OpsItem.status.in_(OPEN_OPS_STATUSES))
        .order_by(OpsItem.created_at.asc())
    )
    items = result.scalars().all()
    return [
        {
            "id": item.id,
            "rider_id": item.rider_id,
            "type": item.type,
            "status": item.status,
            "amount": item.amount,
            "reason": item.reason,
            "created_at": item.created_at.isoformat() if item.created_at else datetime.now(timezone.utc).isoformat(),
        }
        for item in items
    ]


@app.get("/ops/monitoring", dependencies=[Depends(require_staff)])
async def get_ops_monitoring(db: AsyncSession = Depends(get_db)):
    return await read_monitoring(db, telegram_service)


@app.post("/ops/{item_id}/approve", dependencies=[Depends(require_staff)])
async def approve_ops_item(item_id: str, db: AsyncSession = Depends(get_db)):
    # Reserve before contacting PaySwift so a concurrent rejection cannot undo a payment.
    async with db.begin():
        await db.execute(update(OpsItem).where(
            OpsItem.id == item_id, OpsItem.status == "pending"
        ).values(status="processing", processing_started_at=datetime.now(timezone.utc)))

    async with db.begin():
        changed = await db.execute(update(OpsItem).where(
            OpsItem.id == item_id, OpsItem.status == "processing"
        ).values(status="processing").returning(OpsItem))
        item = changed.scalar_one_or_none()
        if item is None:
            previous = await db.get(OpsItem, item_id)
            if previous is None:
                raise HTTPException(404, "Ops item not found")
            if previous.status != "approved":
                raise HTTPException(409, "Only pending items can be approved")
            return {"status": previous.status, "id": previous.id}

        if item.amount and item.amount > 0:
            result = await payswift_client.create_payout(
                rider_id=item.rider_id, amount=item.amount,
                reference=f"Ops manual approval for {item.id}",
                idempotency_key=f"ops_approval_{item.id}",
            )
            if "error" in result:
                raise HTTPException(502, "Payment is awaiting confirmation. Retry approval to reconcile.")
        item.status = "approved"

    if telegram_service.is_configured:
        tg_session = await db.scalar(
            select(TelegramDriverSession).where(
                TelegramDriverSession.rider_id == item.rider_id,
                TelegramDriverSession.status == "active",
                TelegramDriverSession.verified_identity.is_(True),
            ).order_by(TelegramDriverSession.last_active_at.desc()).limit(1)
        )
        if tg_session:
            if tg_session.preferred_language == "en":
                notice = "Ops has approved your dispute."
                if item.amount:
                    notice += f" ₹{item.amount} was processed via PaySwift."
            else:
                notice = "Ops team ne aapka dispute approve kar diya hai."
                if item.amount:
                    notice += f" ₹{item.amount} ka payment PaySwift se process ho gaya hai."
            await telegram_service.client.send_message(chat_id=tg_session.chat_id, text=notice)

    return {"status": "approved", "id": item.id, "amount": item.amount}


@app.post("/ops/{item_id}/reject", dependencies=[Depends(require_staff)])
async def reject_ops_item(item_id: str, db: AsyncSession = Depends(get_db)):
    async with db.begin():
        changed = await db.execute(update(OpsItem).where(
            OpsItem.id == item_id, OpsItem.status == "pending"
        ).values(status="rejected").returning(OpsItem.id))
        if changed.scalar_one_or_none() is None:
            item = await db.get(OpsItem, item_id)
            if item is None:
                raise HTTPException(404, "Ops item not found")
            if item.status != "rejected":
                raise HTTPException(409, "Only pending items can be rejected")
    return {"status": "rejected", "id": item_id}


# --- Ops Dashboard Web Interface ---

@app.get("/ops", response_class=HTMLResponse, dependencies=[Depends(require_staff)])
async def ops_dashboard(request: Request, rider_id: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    pending_items = (
        await db.execute(select(OpsItem).where(OpsItem.status.in_(OPEN_OPS_STATUSES)).order_by(OpsItem.created_at.desc()))
    ).scalars().all()

    resolved_items = (
        await db.execute(select(OpsItem).where(OpsItem.status.in_(("approved", "rejected"))).order_by(OpsItem.created_at.desc()).limit(15))
    ).scalars().all()

    trace_steps = []
    if rider_id:
        trace_steps = (
            await db.execute(select(TraceStep).where(TraceStep.rider_id == rider_id).order_by(TraceStep.id.asc()))
        ).scalars().all()

    approval_count = sum(1 for it in pending_items if it.type == "approval")
    escalation_count = sum(1 for it in pending_items if it.type == "escalation")
    monitoring = await read_monitoring(db, telegram_service)

    return templates.TemplateResponse(
        request=request,
        name="ops.html",
        context={
            "pending_items": pending_items,
            "demo_mode": settings.DEMO_MODE,
            "resolved_items": resolved_items,
            "active_rider_id": rider_id,
            "trace_steps": trace_steps,
            "approval_count": approval_count,
            "escalation_count": escalation_count,
            "alerts": monitoring["alerts"],
        },
    )
