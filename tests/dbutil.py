"""One place that decides which database the tests run on (D1b).

Default: a throw-away SQLite file per test (fast, no setup).
With TEST_DATABASE_URL set (a Postgres URL, e.g. postgresql://user:pw@localhost/minime_test): every test gets its own
empty schema inside that database, so the SAME suite runs on Postgres with full isolation and no cross-test leftovers.
The schema is dropped when the test ends. Never point TEST_DATABASE_URL at Neon or any database you care about.
"""
import os
import uuid
from urllib.parse import quote

from sqlalchemy import create_engine, text

PG_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
USING_POSTGRES = bool(PG_URL)
_created: list[str] = []


def _plain(url: str) -> str:
    """SQLAlchemy URL with the psycopg3 driver, whatever form the URL was given in."""
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def database_url(tmp_path, name: str = "t") -> str:
    """A URL for an empty database for this test (SQLite file, or a fresh Postgres schema)."""
    if not USING_POSTGRES:
        return f"sqlite+pysqlite:///{tmp_path}/{name}.db"
    schema = "t_" + uuid.uuid4().hex[:12]
    admin = create_engine(_plain(PG_URL), future=True, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()
    _created.append(schema)
    sep = "&" if "?" in PG_URL else "?"
    return _plain(PG_URL) + f"{sep}options={quote('-csearch_path=' + schema)}"


def make_engine(tmp_path, name: str = "t"):
    return create_engine(database_url(tmp_path, name), future=True)


def drop_created_schemas() -> None:
    if not _created:
        return
    admin = create_engine(_plain(PG_URL), future=True, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        while _created:
            c.execute(text(f'DROP SCHEMA IF EXISTS "{_created.pop()}" CASCADE'))
    admin.dispose()
