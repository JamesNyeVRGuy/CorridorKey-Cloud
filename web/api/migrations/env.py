"""Alembic environment configuration for CorridorKey (CRKY-49).

Reads CK_DATABASE_URL from environment and targets the 'ck' schema.
Runs migrations against Supabase Postgres via SQLAlchemy engine.
"""

import os
import sys

from alembic import context
from sqlalchemy import create_engine, text

# Add project root to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

# Migration URL — prefer CK_MIGRATION_URL (supabase_admin) over CK_DATABASE_URL (postgres)
DATABASE_URL = (os.environ.get("CK_MIGRATION_URL") or os.environ.get("CK_DATABASE_URL", "")).strip()

if not DATABASE_URL:
    raise RuntimeError("CK_DATABASE_URL or CK_MIGRATION_URL environment variable is required for migrations")


def run_migrations_offline():
    """Run migrations in 'offline' mode — generates SQL without connecting."""
    context.configure(
        url=DATABASE_URL,
        target_metadata=None,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table="alembic_version",
        version_table_schema="ck",
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    """Run migrations in 'online' mode — connects and executes."""
    engine = create_engine(
        DATABASE_URL,
        connect_args={"options": "-c search_path=ck,public"},
    )

    # Alembic creates its version table in ck before the first migration runs, so
    # the schema has to exist already. Look first: CREATE SCHEMA IF NOT EXISTS
    # needs the CREATE privilege even when the schema is there.
    with engine.begin() as connection:
        if not connection.scalar(text("SELECT 1 FROM pg_namespace WHERE nspname = 'ck'")):
            connection.execute(text("CREATE SCHEMA IF NOT EXISTS ck"))

    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=None,
            version_table="alembic_version",
            version_table_schema="ck",
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
