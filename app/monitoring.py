"""Operational alerts for payment confirmation, the Ops queue, and Telegram."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.config import settings
from app.models import AutoSettlement, OpsItem, ProcessedMessage

logger = logging.getLogger("uvicorn.error.quickdrop.monitoring")
OPEN_OPS_STATUSES = ("pending", "processing")


def telegram_status(telegram, now):
    if not telegram.is_configured:
        return {"status": "disabled", "consecutive_failures": 0, "last_success_at": None}

    last_success = telegram.last_successful_poll_at
    last_activity = last_success or telegram.polling_started_at
    stalled = last_activity is None or (
        now - last_activity >= timedelta(seconds=settings.OPS_TELEGRAM_ALERT_STALE_SECONDS)
    )
    if stalled or telegram.consecutive_poll_failures >= settings.OPS_TELEGRAM_ALERT_FAILURES:
        status = "degraded"
    else:
        status = "healthy" if last_success else "starting"
    return {
        "status": status,
        "consecutive_failures": telegram.consecutive_poll_failures,
        "last_success_at": last_success,
    }


async def read_monitoring(db, telegram, *, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=settings.OPS_PAYOUT_ALERT_AGE_SECONDS)
    auto_pending, auto_aged = (await db.execute(
        select(
            func.count(),
            func.count().filter(ProcessedMessage.created_at <= cutoff),
        ).select_from(AutoSettlement)
        .outerjoin(ProcessedMessage, ProcessedMessage.message_id == AutoSettlement.message_id)
        .where(AutoSettlement.status == "pending")
    )).one()
    pending_processing = (OpsItem.status == "processing") & (OpsItem.amount > 0)
    open_items, ops_processing, ops_aged = (await db.execute(
        select(
            func.count(),
            func.count().filter(pending_processing),
            func.count().filter(
                pending_processing,
                func.coalesce(OpsItem.processing_started_at, OpsItem.created_at) <= cutoff,
            ),
        ).where(OpsItem.status.in_(OPEN_OPS_STATUSES))
    )).one()

    telegram_state = telegram_status(telegram, now)
    alerts = {}
    if auto_aged or ops_aged:
        alerts["aging_payouts"] = (
            f"{auto_aged} automatic and {ops_aged} staff payouts have been waiting "
            f"at least {settings.OPS_PAYOUT_ALERT_AGE_SECONDS} seconds for confirmation."
        )
    if open_items >= settings.OPS_QUEUE_ALERT_COUNT:
        alerts["ops_queue_backlog"] = (
            f"{open_items} Ops items are open (alert threshold {settings.OPS_QUEUE_ALERT_COUNT})."
        )
    if telegram_state["status"] == "degraded":
        alerts["telegram_polling"] = (
            "Telegram polling is stalled or repeatedly failing "
            f"({telegram_state['consecutive_failures']} consecutive failures)."
        )

    return {
        "checked_at": now,
        "payouts": {
            "automatic_pending": auto_pending,
            "automatic_aged": auto_aged,
            "ops_processing": ops_processing,
            "ops_aged": ops_aged,
        },
        "ops_queue": {"open_items": open_items},
        "telegram": telegram_state,
        "alerts": alerts,
    }


class OpsMonitor:
    def __init__(self):
        self._active_alerts = set()

    def publish(self, alerts):
        for code, message in alerts.items():
            if code not in self._active_alerts:
                logger.warning("ops_alert_opened code=%s %s", code, message)
        for code in sorted(self._active_alerts.difference(alerts)):
            logger.info("ops_alert_resolved code=%s", code)
        self._active_alerts = set(alerts)

    async def run(self, session_factory, telegram):
        while True:
            try:
                async with session_factory() as db:
                    snapshot = await read_monitoring(db, telegram)
                self.publish(snapshot["alerts"])
            except Exception:
                logger.exception("Ops monitoring check failed")
            await asyncio.sleep(settings.OPS_MONITOR_INTERVAL_SECONDS)
