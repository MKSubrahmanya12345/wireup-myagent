"""Database configuration and session management for PostgreSQL."""

import os
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base

# Get database URL from environment
DATABASE_URL = os.getenv(
    'DATABASE_URL',
    'postgresql+asyncpg://wireup_user:wireup_dev_password@localhost/wireup_dev'
)

# Fix Render's postgres:// URL to postgresql+asyncpg://
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql+asyncpg://', 1)
elif DATABASE_URL.startswith('postgresql://'):
    DATABASE_URL = DATABASE_URL.replace('postgresql://', 'postgresql+asyncpg://', 1)

# Create async engine. SQLite's async driver uses a NullPool and rejects the
# QueuePool sizing arguments, so only pass them for a real server database.
engine_kwargs = {
    'echo': False,  # Set to True to log all SQL queries (useful for debugging)
    'pool_pre_ping': True,  # Verify connections before using them
}
if not DATABASE_URL.startswith('sqlite'):
    engine_kwargs['pool_size'] = 5  # Connection pool size
    engine_kwargs['max_overflow'] = 10  # Max overflow connections

engine = create_async_engine(DATABASE_URL, **engine_kwargs)

# Create async session factory
AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

# Base class for all models
Base = declarative_base()


async def get_db():
    """Dependency for FastAPI routes to get database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db():
    """Initialize database tables (use Alembic for migrations in production).

    `create_all` never alters existing tables, so deployment by "merge and
    Render restarts" would silently keep old columns after a model change.
    Add any model column the live table is missing (idempotent, additive
    only) so a redeploy can never boot against a stale schema.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_model_columns)


def _ensure_model_columns(sync_conn) -> None:
    from sqlalchemy import inspect, text

    import backend.wireup.core.db_models as db_models

    inspector = inspect(sync_conn)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {column['name'] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in have:
                continue
            ddl_type = column.type.compile(dialect=sync_conn.dialect)
            sync_conn.execute(
                text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {ddl_type}')
            )
            if column.index:
                # Raw SQL, never Index(column): attaching an Index object would
                # mutate the model metadata for the rest of the process.
                try:
                    sync_conn.execute(text(
                        f'CREATE INDEX IF NOT EXISTS "ix_{table.name}_{column.name}" '
                        f'ON "{table.name}" ("{column.name}")'
                    ))
                except Exception:
                    pass  # the column matters; a missing index must not block boot

