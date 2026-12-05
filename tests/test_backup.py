from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, insert, select

import dbutil
from app import backup, db
from app.config import Settings

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)


def _settings(key=None):
    return Settings(data_encryption_key=key if key is not None else Fernet.generate_key().decode(), app_secret="test-secret")


def _seed(engine):
    with engine.begin() as c:
        c.execute(insert(db.events).values(
            event_id="e1", idempotency_key="k1", event_name="draft_shown", occurred_at=NOW, recorded_at=NOW,
            user_id="u", app_version="t", payload={"a": 1}))
        c.execute(insert(db.message_records).values(
            message_id="m1", user_id="u", created_at=NOW, updated_at=NOW, channel="telegram", contact_pseudonym="Person A",
            incoming_text="Person A asked about Friday", incoming_text_expires_at=NOW, draft_text="Sure", sent_text="Sure",
            outcome="sent", scorable=True))
        c.execute(insert(db.sender_tags).values(
            tag_id="st_1", user_id="u", label_enc="gAAAA-secret", kind="individual", domain="club", pseudonym="Sender 1",
            created_at=NOW))
        c.execute(insert(db.item_tags).values(message_id="m1", tag_id="st_1", tagged_at=NOW))


def _count(engine, table):
    with engine.connect() as c:
        return c.execute(select(func.count()).select_from(table)).scalar_one()


def test_roundtrip_keeps_own_data_and_leaves_third_party_data_out(tmp_path):
    src = dbutil.make_engine(tmp_path, "src"); db.init_db(src); _seed(src)
    s = _settings()
    data, header = backup.create_backup(src, s)
    assert b"Friday" not in data and b"Person A" not in data           # encrypted
    assert "sender_tags" not in header["tables"] and "item_tags" not in header["tables"]
    assert backup.verify_backup(data, s)["tables"]["events"] == 1

    dst = dbutil.make_engine(tmp_path, "dst")
    out = backup.restore_backup(data, dst, s)
    assert out["restored"]["events"] == 1 and out["restored"]["message_records"] == 1
    with dst.connect() as c:
        row = c.execute(select(db.message_records)).mappings().one()
        ev = c.execute(select(db.events)).mappings().one()
    assert row["sent_text"] == "Sure" and row["scorable"] is True and row["outcome"] == "sent"
    assert row["incoming_text"] is None and row["incoming_text_expires_at"] is None
    assert ev["payload"] == {"a": 1} and ev["occurred_at"].replace(tzinfo=ev["occurred_at"].tzinfo or timezone.utc) == NOW
    assert _count(dst, db.sender_tags) == 0 and _count(dst, db.item_tags) == 0


def test_wrong_key_fails_cleanly(tmp_path):
    src = dbutil.make_engine(tmp_path, "src"); db.init_db(src); _seed(src)
    data, _ = backup.create_backup(src, _settings())
    with pytest.raises(backup.BackupError, match="wrong DATA_ENCRYPTION_KEY"):
        backup.verify_backup(data, _settings())


def test_needs_dedicated_key_unless_allowed(tmp_path):
    src = dbutil.make_engine(tmp_path, "src"); db.init_db(src)
    s = _settings(key="")
    with pytest.raises(backup.BackupError, match="DATA_ENCRYPTION_KEY is not set"):
        backup.create_backup(src, s)
    data, _ = backup.create_backup(src, s, allow_derived_key=True)
    assert backup.verify_backup(data, s, allow_derived_key=True)


def test_restore_refuses_non_empty_target_unless_replace(tmp_path):
    src = dbutil.make_engine(tmp_path, "src"); db.init_db(src); _seed(src)
    s = _settings()
    data, _ = backup.create_backup(src, s)
    with pytest.raises(backup.BackupError, match="already holds data"):
        backup.restore_backup(data, src, s)
    backup.restore_backup(data, src, s, replace=True)
    assert _count(src, db.events) == 1


def test_restore_is_all_or_nothing(tmp_path, monkeypatch):
    src = dbutil.make_engine(tmp_path, "src"); db.init_db(src); _seed(src)
    s = _settings()
    data, _ = backup.create_backup(src, s)
    dst = dbutil.make_engine(tmp_path, "dst")
    real = backup._from_json
    calls = {"n": 0}

    def boom(col, v):
        calls["n"] += 1
        if calls["n"] > 25:
            raise ValueError("boom")
        return real(col, v)
    monkeypatch.setattr(backup, "_from_json", boom)
    with pytest.raises(ValueError):
        backup.restore_backup(data, dst, s)
    assert _count(dst, db.events) == 0 and _count(dst, db.message_records) == 0
