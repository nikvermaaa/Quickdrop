import os
import csv
from pathlib import Path
from datetime import datetime
from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import Rider, Trip, PayoutLine

DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

def normalize_rider_id(r_id: str) -> str:
    r_id = r_id.strip()
    if r_id.startswith("R") and r_id[1:].isdigit():
        return f"R{int(r_id[1:]):03d}"
    return r_id

async def seed_data(session: AsyncSession):
    # 1. Seed riders (if empty)
    rider_count = await session.scalar(select(func.count()).select_from(Rider))
    if not rider_count or rider_count == 0:
        riders_path = DATA_DIR / "riders.csv"
        if riders_path.exists():
            with open(riders_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                seen_riders = set()
                riders = []
                for row in reader:
                    rid = normalize_rider_id(row["rider_id"])
                    if rid in seen_riders:
                        continue
                    seen_riders.add(rid)
                    phone = row.get("phone_number")
                    if not phone:
                        num_part = int(rid[1:]) if rid.startswith("R") and rid[1:].isdigit() else 1
                        phone = f"9800000{num_part:03d}"
                    riders.append(
                        Rider(
                            rider_id=rid,
                            name=row["name"].strip(),
                            city=row["city"].strip(),
                            joined_on=datetime.strptime(row["joined_on"].strip(), "%Y-%m-%d").date(),
                            phone_number=phone.strip(),
                        )
                    )
                session.add_all(riders)
                await session.commit()

    # Backfill historical demo databases from the same fixture used for fresh riders.
    riders_path = DATA_DIR / "riders.csv"
    if riders_path.exists():
        with riders_path.open(encoding="utf-8") as source:
            phones = {
                normalize_rider_id(row["rider_id"]): row.get("phone_number", "").strip()
                for row in csv.DictReader(source)
            }
        riders_without_phone = (
            await session.scalars(select(Rider).where(Rider.phone_number.is_(None)))
        ).all()
        for rider in riders_without_phone:
            rider.phone_number = phones.get(rider.rider_id) or None
        await session.commit()

    # Import newly appended fixture records in one transaction, preserving existing data.
    await append_fixture_rows(session, Trip, Trip.trip_id, trip_rows())
    await append_fixture_rows(session, PayoutLine, PayoutLine.line_id, payout_rows())
    await session.commit()


async def append_fixture_rows(session, model, key, rows):
    seen = set(await session.scalars(select(key)))
    missing = []
    for row in rows:
        row_id = row[key.key]
        if row_id not in seen:
            missing.append(row)
            seen.add(row_id)
    if not missing:
        return

    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(model).on_conflict_do_nothing(index_elements=[key])
    for start in range(0, len(missing), 500):
        await session.execute(statement, missing[start:start + 500])


def trip_rows():
    path = DATA_DIR / "trips.csv"
    if not path.exists():
        return
    with path.open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            distance_km = float(row["distance_km"].strip())
            # The original demo export contains meter values beginning at 800.
            if distance_km >= 800:
                distance_km /= 1000
            yield {
                "trip_id": row["trip_id"].strip(),
                "rider_id": normalize_rider_id(row["rider_id"]),
                "started_at": datetime.fromisoformat(row["started_at"].strip().replace("Z", "+00:00")),
                "status": row["status"].strip(),
                "distance_km": distance_km,
                "surge_multiplier": float(row["surge_multiplier"].strip()),
            }


def payout_rows():
    path = DATA_DIR / "payout_lines.csv"
    if not path.exists():
        return
    with path.open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            yield {
                "line_id": row["line_id"].strip(),
                "payout_date": datetime.strptime(row["payout_date"].strip(), "%Y-%m-%d").date(),
                "rider_id": normalize_rider_id(row["rider_id"]),
                "line_type": row["line_type"].strip(),
                "trip_id": row["trip_id"].strip() or None,
                "amount": int(row["amount"].strip()),
            }
