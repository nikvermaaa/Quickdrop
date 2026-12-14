from contextlib import asynccontextmanager
from typing import AsyncGenerator
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from app.config import settings
from app.models import Base

from urllib.parse import urlsplit, urlunsplit, parse_qs, urlencode

# Support SQLite or Postgres async dialect
db_url = settings.DATABASE_URL
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+asyncpg://", 1)
elif db_url.startswith("postgresql://") and not db_url.startswith("postgresql+asyncpg://"):
    db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

# Handle SSL and clean query params for asyncpg (e.g. Neon, Supabase)
connect_args = {"timeout": 15} if db_url.startswith("sqlite") else {}
if "asyncpg" in db_url:
    parsed = urlsplit(db_url)
    query_params = parse_qs(parsed.query)
    ssl_required = False
    if "sslmode" in query_params:
        mode = query_params.pop("sslmode")[0]
        if mode in ("require", "verify-ca", "verify-full"):
            ssl_required = True
    query_params.pop("channel_binding", None)
    if ssl_required:
        connect_args["ssl"] = True
    clean_query = urlencode(query_params, doseq=True)
    db_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, clean_query, parsed.fragment))

engine = create_async_engine(
    db_url,
    echo=False,
    future=True,
    pool_pre_ping=True,
    connect_args=connect_args,
)

async_session = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

async def init_db():
    async with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            await conn.execute(text("SELECT pg_advisory_xact_lock(74345009)"))
        elif conn.dialect.name == "sqlite":
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(apply_schema_upgrades)


def apply_schema_upgrades(conn):
    conn.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS schema_revisions (version INTEGER PRIMARY KEY)"
    )
    applied = set(conn.execute(text("SELECT version FROM schema_revisions")).scalars())
    upgrades = (
        (1, add_legacy_rider_and_telegram_columns),
        (2, add_ops_processing_timestamp),
    )
    for version, upgrade in upgrades:
        if version not in applied:
            upgrade(conn)
            conn.execute(text("INSERT INTO schema_revisions (version) VALUES (:version)"), {"version": version})


def add_legacy_rider_and_telegram_columns(conn):
    """Upgrade volumes created before rider phone numbers and verified Telegram links."""
    schema = inspect(conn)
    if "phone_number" not in {column["name"] for column in schema.get_columns("riders")}:
        conn.exec_driver_sql("ALTER TABLE riders ADD COLUMN phone_number VARCHAR(32)")
        conn.exec_driver_sql("CREATE INDEX ix_riders_phone_number ON riders (phone_number)")
    if "verified_identity" not in {
        column["name"] for column in schema.get_columns("telegram_driver_sessions")
    }:
        conn.exec_driver_sql(
            "ALTER TABLE telegram_driver_sessions "
            "ADD COLUMN verified_identity BOOLEAN NOT NULL DEFAULT FALSE"
        )


def add_ops_processing_timestamp(conn):
    if "processing_started_at" not in {column["name"] for column in inspect(conn).get_columns("ops_items")}:
        timestamp_type = "TIMESTAMP WITH TIME ZONE" if conn.dialect.name == "postgresql" else "DATETIME"
        conn.exec_driver_sql(f"ALTER TABLE ops_items ADD COLUMN processing_started_at {timestamp_type}")


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        try:
            yield session
        finally:
            await session.close()
