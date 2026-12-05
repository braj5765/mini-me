"""Alembic (D1b): the schema is created and changed by migrations, and db.py and the migrations can never disagree."""
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text

import dbutil
from app import db, dbmigrations


def _fresh(tmp_path):
    return dbutil.make_engine(tmp_path, "mig")


def _diff(engine):
    with engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn, opts={"compare_type": False}), db.metadata)


def test_a_new_database_is_built_by_the_migrations_and_matches_db_py(tmp_path):
    eng = _fresh(tmp_path)
    out = dbmigrations.upgrade(eng)
    assert out["before"] is None and out["after"] == dbmigrations.head_revision() and out["stamped"] is False
    tables = set(inspect(eng).get_table_names())
    assert set(db.metadata.tables) <= tables and "alembic_version" in tables
    assert _diff(eng) == []            # no table, column, index or constraint differs from app/db.py


def test_upgrading_twice_changes_nothing(tmp_path):
    eng = _fresh(tmp_path)
    dbmigrations.upgrade(eng)
    again = dbmigrations.upgrade(eng)
    assert again["before"] == again["after"] == dbmigrations.head_revision()
    assert _diff(eng) == []


def test_a_database_made_by_create_all_is_stamped_and_keeps_its_rows(tmp_path):
    """This is the live Neon database: made by create_all, no alembic_version table, real rows in it."""
    eng = _fresh(tmp_path)
    db.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("INSERT INTO self_model_items (item_id, user_id, layer, text, source, status, version, created_at, updated_at) "
                       "VALUES ('sm_keepme', 'braj', 'voice', 'casual and short', 'manual', 'active', 1, '2026-11-01 10:00:00', '2026-11-01 10:00:00')"))
    out = dbmigrations.upgrade(eng)
    assert out["before"] is None and out["stamped"] is True and out["after"] == dbmigrations.head_revision()
    with eng.connect() as c:
        assert c.execute(text("SELECT text FROM self_model_items WHERE item_id = 'sm_keepme'")).scalar_one() == "casual and short"
    assert _diff(eng) == []


def test_init_db_reports_the_schema_revision_and_is_repeatable(tmp_path):
    eng = _fresh(tmp_path)
    first = db.init_db(eng, raise_migration_errors=True)
    assert first["schema"]["after"] == dbmigrations.head_revision()
    second = db.init_db(eng, raise_migration_errors=True)
    assert second["schema"]["before"] == second["schema"]["after"]


def test_the_baseline_can_be_taken_back_to_an_empty_database(tmp_path):
    from alembic import command
    eng = _fresh(tmp_path)
    dbmigrations.upgrade(eng)
    cfg = dbmigrations._config()
    with eng.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "base")
    left = set(inspect(eng).get_table_names()) & set(db.metadata.tables)
    assert left == set()
