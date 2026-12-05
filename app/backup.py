"""Encrypted logical backup and restore (D1b). Neon Free has no scheduled backups, only a 6-hour restore window and
one manual snapshot (checked 5 Dec 2026), so Braj takes his own: `python -m scripts.backup create`.

What it is: every table read through SQLAlchemy (so it works on Postgres and SQLite, no pg_dump needed), written as JSON
lines, gzipped, then encrypted with the dedicated DATA_ENCRYPTION_KEY (Fernet). A file that is lost or leaked is
unreadable without that key; a wrong key fails cleanly.

What it leaves OUT, on purpose (the 7-day and 30-day rules must not be outlived by a backup that lives for months):
- `pseudonym_mappings` (the encrypted real-name <-> Person A mapping, deleted after 7 days): never written.
- `message_records.incoming_text` and its expiry: written as empty (the other person's masked text).
- `sender_tags` and `item_tags` (labels of people and groups, deleted after 30 days unused): never written; they are a
  convenience and are simply retyped after a restore.
Derived data is kept: events, the user's own masked replies, drafts, scores inputs, the self-model, Telegram thread ids,
API-token HASHES (not tokens). Restore refuses a non-empty target unless told to replace.
"""
import gzip
import io
import json
import logging
from datetime import date, datetime, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Boolean, DateTime, delete, func, insert, select
from sqlalchemy.engine import Engine

from app import db, dbmigrations
from app.config import Settings, get_settings
from app.privacy.crypto import has_dedicated_key

log = logging.getLogger("minime.backup")

FORMAT = "mini-me-backup/1"
EXCLUDED_TABLES = {"pseudonym_mappings", "sender_tags", "item_tags"}
BLANKED_COLUMNS = {"message_records": {"incoming_text", "incoming_text_expires_at"}}
MAX_BYTES = 150 * 1024 * 1024            # a few MB is normal; this is only a sanity ceiling for in-memory encryption


class BackupError(RuntimeError):
    pass


def _key(settings: Settings, allow_derived_key: bool) -> bytes:
    keys = [k.strip() for k in (settings.data_encryption_key or "").split(",") if k.strip()]
    if keys:
        return keys[0].encode()
    if not allow_derived_key:
        raise BackupError("DATA_ENCRYPTION_KEY is not set. A backup must be encrypted with the dedicated key "
                          "(the same one as on Render). To use the weaker key derived from APP_SECRET anyway, "
                          "pass --allow-derived-key.")
    from app.privacy.crypto import _derived_key
    return _derived_key(settings)


def _jsonable(v: Any) -> Any:
    if isinstance(v, datetime):
        return {"$dt": (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()}
    if isinstance(v, date):
        return {"$d": v.isoformat()}
    return v


def _from_json(col, v: Any) -> Any:
    if isinstance(v, dict) and "$dt" in v:
        return datetime.fromisoformat(v["$dt"])
    if isinstance(v, dict) and "$d" in v:
        return date.fromisoformat(v["$d"])
    return v


def backed_up_tables() -> list[str]:
    return sorted(t for t in db.metadata.tables if t not in EXCLUDED_TABLES)


def create_backup(engine: Engine, settings: Settings | None = None, *, allow_derived_key: bool = False) -> tuple[bytes, dict]:
    """(encrypted file bytes, header). The header says what is in it (table row counts, schema revision)."""
    s = settings or get_settings()
    key = _key(s, allow_derived_key)
    buf = io.BytesIO()
    counts: dict[str, int] = {}
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        body = io.BytesIO()
        with engine.connect() as conn:
            for name in backed_up_tables():
                table = db.metadata.tables[name]
                blank = BLANKED_COLUMNS.get(name, set())
                n = 0
                for row in conn.execute(select(table)).mappings():
                    values = {c: (None if c in blank else _jsonable(v)) for c, v in row.items()}
                    body.write((json.dumps({"t": name, "r": values}, ensure_ascii=False) + "\n").encode("utf-8"))
                    n += 1
                counts[name] = n
        header = {"format": FORMAT, "created_at": datetime.now(timezone.utc).isoformat(),
                  "schema_revision": dbmigrations.current_revision(engine), "tables": counts,
                  "excluded": sorted(EXCLUDED_TABLES), "blanked": {k: sorted(v) for k, v in BLANKED_COLUMNS.items()}}
        gz.write((json.dumps(header) + "\n").encode("utf-8"))
        gz.write(body.getvalue())
    raw = buf.getvalue()
    if len(raw) > MAX_BYTES:
        raise BackupError(f"The backup is {len(raw) // 1024 // 1024} MB, over the {MAX_BYTES // 1024 // 1024} MB this tool handles.")
    return Fernet(key).encrypt(raw), header


def _read(data: bytes, settings: Settings, allow_derived_key: bool) -> tuple[dict, list[dict]]:
    try:
        raw = Fernet(_key(settings, allow_derived_key)).decrypt(data)
    except InvalidToken:
        raise BackupError("Could not decrypt the file: wrong DATA_ENCRYPTION_KEY, or the file is damaged.") from None
    lines = gzip.decompress(raw).decode("utf-8").splitlines()
    header = json.loads(lines[0])
    if header.get("format") != FORMAT:
        raise BackupError(f"Unknown backup format: {header.get('format')!r}")
    return header, [json.loads(l) for l in lines[1:] if l.strip()]


def verify_backup(data: bytes, settings: Settings | None = None, *, allow_derived_key: bool = False) -> dict:
    """Decrypt and check that every table's row count matches the header. Returns the header."""
    header, rows = _read(data, settings or get_settings(), allow_derived_key)
    seen: dict[str, int] = {}
    for r in rows:
        seen[r["t"]] = seen.get(r["t"], 0) + 1
    for name, n in header["tables"].items():
        if seen.get(name, 0) != n:
            raise BackupError(f"Table {name}: header says {n} rows, file has {seen.get(name, 0)}.")
    return header


def restore_backup(data: bytes, engine: Engine, settings: Settings | None = None, *, replace: bool = False,
                   allow_derived_key: bool = False) -> dict:
    """Bring the schema to head, then load every row. Refuses a target that already holds data unless replace=True
    (which empties the backed-up tables first). One transaction: it all happens or nothing does."""
    s = settings or get_settings()
    header, rows = _read(data, s, allow_derived_key)
    dbmigrations.upgrade(engine)
    names = backed_up_tables()
    with engine.begin() as conn:
        present = {n: conn.execute(select(func.count()).select_from(db.metadata.tables[n])).scalar_one() for n in names}
        if any(present.values()):
            if not replace:
                raise BackupError("The target database already holds data (" + ", ".join(f"{k} {v}" for k, v in present.items() if v)
                                  + "). Restore into an empty database, or pass --replace to empty these tables first.")
            for n in names:
                conn.execute(delete(db.metadata.tables[n]))
        restored: dict[str, int] = {}
        for r in rows:
            table = db.metadata.tables.get(r["t"])
            if table is None or r["t"] in EXCLUDED_TABLES:
                continue
            values = {c: _from_json(table.c[c], v) for c, v in r["r"].items() if c in table.c}
            conn.execute(insert(table).values(**values))
            restored[r["t"]] = restored.get(r["t"], 0) + 1
    return {"restored": restored, "header": header}
