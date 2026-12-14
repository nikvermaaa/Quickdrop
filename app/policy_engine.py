from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, date, timezone, timedelta
from typing import List, Dict, Any, Optional
try:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models import Rider, Trip, PayoutLine
except ImportError:
    select = None
    AsyncSession = Any
    Rider = Trip = PayoutLine = None
IST = timezone(timedelta(hours=5, minutes=30))

def to_ist(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)

def to_ist_date(dt: datetime) -> date:
    return to_ist(dt).date()

def normalize_rider_id(r_id: str) -> str:
    r_id = r_id.strip()
    if r_id.startswith("R") and r_id[1:].isdigit():
        return f"R{int(r_id[1:]):03d}"
    return r_id

def calculate_trip_fare(distance_km: float, surge_multiplier: float) -> int:
    """
    Every completed trip pays ₹25 base + ₹6 for each km after the first 2 km.
    If the trip had a surge multiplier, it applies to the whole trip fare (base + distance).
    Round each trip to the nearest rupee, 0.5 rounds up.
    """
    distance_fare = max(Decimal(0), (Decimal(str(distance_km)) - 2) * 6)
    fare = (25 + distance_fare) * Decimal(str(surge_multiplier))
    return int(fare.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def is_within_7_days(event_date: date, reference_date: date) -> bool:
    diff = (reference_date - event_date).days
    return 0 <= diff <= 7

class DisputeAuditResult:
    def __init__(
        self,
        item_type: str,  # "surge", "unpaid_trip", "daily_incentive", "duplicate_penalty"
        amount: int,
        date_ref: date,
        trip_id: Optional[str] = None,
        reason: str = "",
    ):
        self.item_type = item_type
        self.amount = amount
        self.date_ref = date_ref
        self.trip_id = trip_id
        self.reason = reason

    def to_dict(self) -> Dict[str, Any]:
        return {
            "item_type": self.item_type,
            "amount": self.amount,
            "date": self.date_ref.isoformat(),
            "trip_id": self.trip_id,
            "reason": self.reason,
        }

async def audit_rider_account(
    session: AsyncSession,
    rider_id: str,
    reference_time: datetime,
    filter_trip_ids: Optional[List[str]] = None,
    filter_dates: Optional[List[date]] = None,
) -> List[DisputeAuditResult]:
    """
    Audits the rider's trips and payout lines against policy for the last 7 days.
    """
    ref_date = to_ist_date(reference_time)
    results: List[DisputeAuditResult] = []

    norm_rider = normalize_rider_id(rider_id)
    rider_ids = list({rider_id, norm_rider})

    # Keep full-day trips for incentive counts and scope individual claims below.
    trips_query = select(Trip).where(Trip.rider_id.in_(rider_ids))
    trips_res = await session.execute(trips_query)
    all_trips = trips_res.scalars().all()

    # 2. Fetch all payout lines for rider
    lines_query = select(PayoutLine).where(PayoutLine.rider_id.in_(rider_ids))
    lines_res = await session.execute(lines_query)
    all_lines = lines_res.scalars().all()

    # Group payout lines by trip_id and by date
    trip_payouts: Dict[str, List[PayoutLine]] = {}
    date_payouts: Dict[date, List[PayoutLine]] = {}
    for line in all_lines:
        if line.trip_id:
            trip_payouts.setdefault(line.trip_id, []).append(line)
        date_payouts.setdefault(line.payout_date, []).append(line)

    # Group trips by IST date
    trips_by_date: Dict[date, List[Trip]] = {}
    for trip in all_trips:
        trip_date = to_ist_date(trip.started_at)
        trips_by_date.setdefault(trip_date, []).append(trip)

    # Determine dates to inspect
    if filter_dates:
        dates_to_check = filter_dates
    elif filter_trip_ids:
        dates_to_check = [
            day for day, trips in trips_by_date.items()
            if any(trip.trip_id in filter_trip_ids for trip in trips)
        ]
    else:
        all_dates = set(trips_by_date.keys()).union(date_payouts.keys())
        dates_to_check = all_dates
    dates_to_check = sorted({day for day in dates_to_check if is_within_7_days(day, ref_date)})
    scoped_dates = set(dates_to_check)

    # --- Check Trip-level discrepancies ---
    for trip in all_trips:
        trip_date = to_ist_date(trip.started_at)
        if trip_date not in scoped_dates or (filter_trip_ids and trip.trip_id not in filter_trip_ids):
            continue

        if trip.status == "completed":
            expected_fare = calculate_trip_fare(trip.distance_km, trip.surge_multiplier)
            lines = [line for line in trip_payouts.get(trip.trip_id, []) if line.line_type == "trip"]
            actual_paid = sum(line.amount for line in lines)
            discrepancy = expected_fare - actual_paid

            if discrepancy > 0:
                if len(lines) == 0:
                    results.append(
                        DisputeAuditResult(
                            item_type="unpaid_trip",
                            amount=discrepancy,
                            date_ref=trip_date,
                            trip_id=trip.trip_id,
                            reason=f"Trip {trip.trip_id} on {trip_date} was completed but not paid. Expected ₹{expected_fare}.",
                        )
                    )
                else:
                    results.append(
                        DisputeAuditResult(
                            item_type="surge" if trip.surge_multiplier > 1.0 else "underpaid_trip",
                            amount=discrepancy,
                            date_ref=trip_date,
                            trip_id=trip.trip_id,
                            reason=f"Trip {trip.trip_id} on {trip_date} (surge {trip.surge_multiplier}x): expected ₹{expected_fare}, paid ₹{actual_paid}. Difference ₹{discrepancy}.",
                        )
                    )

    # --- Check Cancellation Penalties ---
    for trip in all_trips:
        day = to_ist_date(trip.started_at)
        if day not in scoped_dates or (filter_trip_ids and trip.trip_id not in filter_trip_ids):
            continue
        penalties = [
            line for line in trip_payouts.get(trip.trip_id, [])
            if line.line_type == "cancellation_penalty"
        ]
        deducted = -sum(line.amount for line in penalties)
        allowed = 10 if trip.status == "cancelled_by_rider" else 0
        if deducted > allowed:
            refund = deducted - allowed
            results.append(DisputeAuditResult(
                item_type="duplicate_penalty", amount=refund, date_ref=day, trip_id=trip.trip_id,
                reason=f"Trip {trip.trip_id} on {day}: ₹{deducted} in cancellation penalties, ₹{allowed} allowed. ₹{refund} extra deducted.",
            ))

    # A trip-specific dispute does not settle separate daily incentive claims.
    if not filter_trip_ids:
        for day in dates_to_check:
            completed = sum(trip.status == "completed" for trip in trips_by_date.get(day, []))
            incentive_paid = sum(
                line.amount for line in date_payouts.get(day, [])
                if line.line_type == "daily_incentive"
            )
            if completed >= 12 and incentive_paid < 150:
                balance = 150 - incentive_paid
                results.append(DisputeAuditResult(
                    item_type="daily_incentive", amount=balance, date_ref=day,
                    reason=f"Completed {completed} trips on {day}. ₹{incentive_paid} of the ₹150 daily incentive was paid. ₹{balance} remains.",
                ))

    return results
