"""D2b: retry queue, dedupe and NFR-6 checks."""
import pathlib
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

import dbutil
from app import db
from app.events import EventName, EventWriter
from app.events import writer as w
from app.events.writer import make_key
from test_hosting import swept, H  # noqa: F401  (fixture + header)
from test_telegram import api, env  # noqa: F401  (fixtures swept needs)

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _count(engine):
    with engine.connect() as c:
        return c.execute(select(func.count()).select_from(db.events)).scalar_one()


def _down(monkeypatch, engine):
    def begin(*a, **k):
        raise OperationalError("insert", {}, Exception("server closed the connection"))
    monkeypatch.setattr(engine, "begin", begin)


def _up(monkeypatch):
    monkeypatch.undo()


def _log(writer, n, **kw):
    return writer.log(EventName.draft_copied, message_id=f"m{n}", idempotency_key=f"k{n}", payload={"copy_no": n},
                      channel="web", **kw)


# ------------------------------------------------------------------ retry queue
def test_a_blip_does_not_block_and_the_event_is_written_when_the_database_returns(engine, monkeypatch):
    writer = EventWriter(engine)
    _down(monkeypatch, engine)
    event_id, inserted = _log(writer, 1, occurred_at=T0)          # does not raise
    assert inserted is False and w.pending_count() == 1
    _up(monkeypatch)
    assert _count(engine) == 0
    _log(writer, 2)                                               # next write catches up
    assert w.pending_count() == 0 and _count(engine) == 2
    with engine.connect() as c:
        row = c.execute(select(db.events).where(db.events.c.idempotency_key == "k1")).mappings().one()
    assert row["event_id"] == event_id                           # the id handed out earlier is the one stored
    assert (row["occurred_at"] if row["occurred_at"].tzinfo else row["occurred_at"].replace(tzinfo=timezone.utc)) == T0  # the time of the action, not of the retry
    assert w.pending_stats()["written_late"] == 1


def test_flush_waits_while_the_database_is_still_down(engine, monkeypatch):
    writer = EventWriter(engine)
    _down(monkeypatch, engine)
    _log(writer, 1); _log(writer, 2)
    assert w.flush_pending()["pending"] == 2 and w.flush_pending()["retried"] == 0
    _up(monkeypatch)
    out = w.flush_pending()
    assert out["retried"] == 2 and out["pending"] == 0 and _count(engine) == 2


def test_order_is_kept(engine, monkeypatch):
    writer = EventWriter(engine)
    _down(monkeypatch, engine)
    for n in (1, 2, 3):
        _log(writer, n, occurred_at=T0 + timedelta(minutes=n))
    _up(monkeypatch)
    w.flush_pending()
    with engine.connect() as c:
        keys = [r[0] for r in c.execute(select(db.events.c.idempotency_key).order_by(db.events.c.recorded_at, db.events.c.occurred_at))]
    assert keys == ["k1", "k2", "k3"]


def test_a_user_retry_of_a_parked_event_never_makes_a_duplicate(engine, monkeypatch):
    writer = EventWriter(engine)
    _down(monkeypatch, engine)
    _log(writer, 1)                                              # parked
    _up(monkeypatch)
    _, inserted = _log(writer, 1)                                # the user taps again: same key, written now
    assert inserted is True
    w.flush_pending()                                            # the parked copy finds the key taken
    assert _count(engine) == 1 and w.pending_count() == 0


def test_a_bad_event_still_raises_and_is_not_parked(engine):
    writer = EventWriter(engine)
    with pytest.raises(ValueError):
        writer.log("not_an_event", message_id="m", idempotency_key="k")
    with pytest.raises(ValueError):
        writer.log(EventName.draft_copied, message_id="m")      # repeatable event without a key
    with pytest.raises(ValueError):
        writer.log(EventName.draft_copied, message_id="m", idempotency_key="k", channel="carrier pigeon")
    assert w.pending_count() == 0 and w.pending_stats()["dropped"] == 0


def test_log_safe_never_raises_and_returns_none_for_a_bad_event(engine):
    assert EventWriter(engine).log_safe("not_an_event", message_id="m", idempotency_key="k") is None


def test_the_queue_is_capped_and_counts_what_it_drops(engine, monkeypatch):
    monkeypatch.setattr(w, "PENDING_MAX", 3)
    writer = EventWriter(engine)
    with monkeypatch.context() as m:
        _down(m, engine)
        for n in range(5):
            _log(writer, n)
    assert w.pending_count() == 3 and w.pending_stats()["dropped"] == 2
    w.flush_pending()
    with engine.connect() as c:
        keys = sorted(r[0] for r in c.execute(select(db.events.c.idempotency_key)))
    assert keys == ["k2", "k3", "k4"]                            # the newest are kept


def test_events_parked_too_long_are_dropped(engine, monkeypatch):
    writer = EventWriter(engine)
    with monkeypatch.context() as m:
        _down(m, engine)
        _log(writer, 1)
    engine_, row, parked = w._pending[0]
    w._pending[0] = (engine_, row, parked - w.PENDING_MAX_AGE - timedelta(minutes=1))
    out = w.flush_pending()
    assert out["pending"] == 0 and out["dropped"] == 1 and _count(engine) == 0


def test_a_row_the_database_will_never_accept_is_dropped_not_retried_forever(engine, monkeypatch):
    writer = EventWriter(engine)
    with monkeypatch.context() as m:
        _down(m, engine)
        _log(writer, 1); _log(writer, 2)
    e, row, t = w._pending[0]
    w._pending[0] = (e, {**row, "user_id": None}, t)              # NOT NULL violation
    out = w.flush_pending()
    assert out["dropped"] == 1 and out["retried"] == 1 and out["pending"] == 0


def test_nothing_parked_ever_reaches_the_log_text(engine, monkeypatch, caplog):
    writer = EventWriter(engine)
    with caplog.at_level("DEBUG"), monkeypatch.context() as m:
        _down(m, engine)
        writer.log(EventName.message_received, message_id="m1", payload={"incoming_text": "Call Priya on Friday"})
    assert "Priya" not in caplog.text and "message_received" in caplog.text


# ------------------------------------------------------------------ sweep / healthz report it
def test_sweep_writes_parked_events_and_reports_them(swept, monkeypatch):
    eng = swept.deps.engine
    writer = EventWriter(eng)
    with monkeypatch.context() as m:
        _down(m, eng)
        _log(writer, 1)
    assert w.pending_count() == 1
    r = swept.post("/tasks/sweep", headers=H).json()
    assert r["events"]["retried"] == 1 and r["events"]["pending"] == 0
    assert _count(eng) == 1
    assert "events" not in swept.post("/tasks/sweep", headers=H).json()      # nothing to report once clear


def test_healthz_shows_the_parked_count(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import get_settings
    monkeypatch.setenv("DATABASE_URL", dbutil.database_url(tmp_path, "rt"))
    get_settings.cache_clear(); db.get_engine.cache_clear()
    from app.main import app
    with TestClient(app) as c:
        eng = db.get_engine()
        with monkeypatch.context() as m:
            _down(m, eng)
            _log(EventWriter(eng), 1)
        assert c.get("/healthz").json()["events_pending"] == 1
        w.flush_pending()
        assert "events_pending" not in c.get("/healthz").json()
    db.get_engine.cache_clear()


# ------------------------------------------------------------------ dedupe
def test_same_key_twice_is_one_row(engine):
    writer = EventWriter(engine)
    a = _log(writer, 1); b = _log(writer, 1)
    assert a[0] == b[0] and (a[1], b[1]) == (True, False) and _count(engine) == 1


def test_once_per_message_events_dedupe_by_message(engine):
    writer = EventWriter(engine)
    first = writer.log(EventName.draft_generated, message_id="m1")
    again = writer.log(EventName.draft_generated, message_id="m1", payload={"x": 1})
    assert first[0] == again[0] and again[1] is False and _count(engine) == 1


def test_repeatable_events_with_different_keys_are_kept(engine):
    writer = EventWriter(engine)
    for n in (1, 2, 3):
        writer.log(EventName.draft_copied, message_id="m1", idempotency_key=make_key("draft_copied", "m1", n))
    assert _count(engine) == 3


def test_make_key_is_stable_and_discriminating():
    assert make_key("a", "m", 1) == make_key("a", "m", 1)
    assert make_key("a", "m", 1) != make_key("a", "m", 2) != make_key("b", "m", 2)


def test_concurrent_writers_with_one_key_make_one_row(tmp_path):
    eng = dbutil.make_engine(tmp_path, "conc"); db.metadata.create_all(eng)
    errors = []

    def go():
        try:
            EventWriter(eng).log(EventName.draft_copied, message_id="m", idempotency_key="same", channel="web")
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert not errors and _count(eng) == 1


# ------------------------------------------------------------------ NFR-6 audit
def test_every_event_write_goes_through_the_writer():
    """The retry queue and the dedupe only protect writes that use EventWriter. No other code may insert into events."""
    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for f in root.rglob("*.py"):
        if f.relative_to(root).as_posix() in ("events/writer.py",) or "dbmigrations" in f.parts or f.name == "backup.py":
            continue
        text = f.read_text(encoding="utf-8")
        if "insert(db.events" in text or "insert(events" in text or "_upsert(" in text and "db.events" in text:
            offenders.append(f.name)
    assert offenders == []


def test_unreachable_database_never_stops_the_log_calls_the_app_makes(engine, monkeypatch):
    """NFR-6 across the event names the loop emits: none of them raises when the connection drops."""
    writer = EventWriter(engine)
    _down(monkeypatch, engine)
    for i, name in enumerate([EventName.message_received, EventName.draft_generated, EventName.autonomy_decision,
                              EventName.draft_shown, EventName.draft_sent, EventName.draft_discarded,
                              EventName.not_replying, EventName.outcome_unknown]):
        writer.log(name, message_id="m1", idempotency_key=f"k{i}")
    assert w.pending_count() == 8
