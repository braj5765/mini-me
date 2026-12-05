"""Schema migrations with Alembic (D1b). Replaces `metadata.create_all` as the way the schema is created and changed.

How it runs
- The app calls `upgrade(engine)` at every start (app/db.py `init_db`), and `python -m app.migrate` does the same by
  hand. `alembic upgrade head` from a shell works too (alembic.ini at the repo root).
- On a brand-new database it builds everything from revision 0001. On a database that is already at head it does
  nothing but one cheap query.
- On a database that was created by `create_all` (everything before D1b, including the live Neon database), there is no
  `alembic_version` table yet: the old one-off data migration (plaintext sender-tag labels) is applied first, the
  database is **stamped** 0001 (revision 0001 is exactly that old schema), then upgraded. No data moves.
- On Postgres a transaction-level advisory lock keeps two starting instances from migrating at the same time.

Adding a change later: edit `app/db.py`, then `alembic revision --autogenerate -m "what changed"`, read the generated
file, commit it. A test (tests/test_migrations.py) fails if db.py and the migrations ever disagree.
"""
import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

log = logging.getLogger("minime.dbmigrations")

BASELINE = "0001"
_LOCK_KEY = 7_272_718_001          # arbitrary constant for pg_advisory_xact_lock
_APP_TABLES = {"events", "message_records", "telegram_threads", "self_model_items", "api_tokens", "sender_tags", "item_tags"}


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent))
    return cfg


def head_revision() -> str:
    return ScriptDirectory.from_config(_config()).get_current_head()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def upgrade(engine: Engine) -> dict:
    """Bring the schema to the newest revision. Returns {"before", "after", "stamped"} (plus "legacy_data": what the old
    one-off data migration did, only when an existing pre-Alembic database was stamped)."""
    from app import migrations   # imported here: it needs db.py, which imports this module lazily

    cfg = _config()
    before = current_revision(engine)
    stamped, legacy_data, legacy_error = False, None, None
    if before is None and set(inspect(engine).get_table_names()) & _APP_TABLES:
        # Created by create_all before Alembic existed. Finish the old data migration, then stamp the baseline.
        try:
            legacy_data = migrations.run_all(engine)
        except Exception as e:  # noqa: BLE001
            # The data job is all-or-nothing and can simply be re-run: stamping is still right (the SCHEMA is the
            # baseline either way). The caller decides whether this is fatal (init_db).
            legacy_error = e
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.stamp(cfg, BASELINE)
        stamped = True
        log.info("existing database stamped at revision %s", BASELINE)
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_KEY})
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
    after = current_revision(engine)
    if after != before:
        log.info("schema upgraded: %s -> %s", before, after)
    out = {"before": before, "after": after, "stamped": stamped}
    if legacy_data is not None:
        out["legacy_data"] = legacy_data
    if legacy_error is not None:
        out["legacy_error"] = legacy_error      # an exception object, for init_db only
    return out
