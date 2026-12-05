"""Alembic environment (D1b). Used two ways:
- from code: `app.dbmigrations.upgrade(engine)` passes an open connection in `config.attributes["connection"]`;
- from the command line: `alembic upgrade head` (alembic.ini at the repo root) connects with DATABASE_URL.
"""
from alembic import context
from sqlalchemy import create_engine

from app import db
from app.config import get_settings

target_metadata = db.metadata


def _configure(connection) -> None:
    context.configure(
        connection=connection, target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",   # SQLite cannot ALTER most things in place
        compare_type=False,                                     # JSON vs JSONB variants would be noise
    )


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _configure(connection)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(get_settings().sqlalchemy_url, future=True)
    with engine.connect() as conn:
        _configure(conn)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Offline (SQL script) mode is not used here. Run `alembic upgrade head` against a database.")
run_migrations_online()
