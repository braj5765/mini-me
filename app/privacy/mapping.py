"""The encrypted pseudonym mapping and the 7-day purge of third-party text (D3b; 5.14 pt 3, 5.16, 5.21 pt 2).

One row per message: `pseudonym_mappings.state_enc` is the whole `MaskState` (real value behind every token) as ONE
Fernet token. It is read only to (a) keep tokens stable while a thread continues, (b) put real values back in a draft
for the signed-in user's own screen. It is never sent to a model, never put in an event or a log.

Deleting: `purge_third_party` removes, for every message whose third-party text has expired (7 days) or whose outcome
is final (capture is done, the classifier has run): the incoming text, its mapping, and the held-draft reveal. The
draft and the user's own reply stay (masked); after the purge they show their tokens (Person A, [phone 1]).
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

from app import db
from app.config import Settings, get_settings
from app.privacy.crypto import decrypt_text, encrypt_text
from app.privacy.masking import Masker, MaskState

log = logging.getLogger("minime.mapping")

THIRD_PARTY_TEXT_DAYS = 7          # 5.14 pt 3 [adjustable after testing]
FINAL_OUTCOME_GRACE = timedelta(hours=1)   # after the outcome is final, wait this long (the classifier and any undo) then purge


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _upsert(engine: Engine):
    return pg_insert if engine.dialect.name == "postgresql" else sqlite_insert


def load_state(engine: Engine, message_id: str, settings: Settings | None = None) -> MaskState:
    """The thread's state, or a fresh one (also after the mapping was deleted: tokens then start again)."""
    with engine.connect() as c:
        enc = c.execute(select(db.pseudonym_mappings.c.state_enc)
                        .where(db.pseudonym_mappings.c.message_id == message_id)).scalar()
    if not enc:
        return MaskState()
    try:
        return MaskState(json.loads(decrypt_text(enc, settings)))
    except Exception:  # noqa: BLE001  (wrong key / damaged: do not guess, start clean; class only, never the content)
        log.error("pseudonym mapping for a message could not be read; starting a new one")
        return MaskState()


def save_state(engine: Engine, message_id: str, state: MaskState, settings: Settings | None = None,
               now: datetime | None = None) -> None:
    if not state.items:
        return                      # nothing real was masked: no row, nothing to protect or delete
    now = now or _utcnow()
    enc = encrypt_text(json.dumps(state.to_dict(), ensure_ascii=False), settings)
    stmt = _upsert(engine)(db.pseudonym_mappings).values(
        message_id=message_id, state_enc=enc, created_at=now, expires_at=now + timedelta(days=THIRD_PARTY_TEXT_DAYS))
    stmt = stmt.on_conflict_do_update(index_elements=["message_id"], set_={"state_enc": enc})   # expiry stays as first set
    with engine.begin() as c:
        c.execute(stmt)


def known_names(engine: Engine, settings: Settings | None = None) -> list[str]:
    """Names of the user's own individual contacts (decrypted tag labels), for local name detection."""
    out: list[str] = []
    with engine.connect() as c:
        rows = c.execute(select(db.sender_tags.c.label_enc).where(db.sender_tags.c.kind == "individual")).all()
    for (enc,) in rows:
        try:
            out.append(decrypt_text(enc, settings))
        except Exception:  # noqa: BLE001
            continue
    return out


def masker_for(engine: Engine, message_id: str, settings: Settings | None = None) -> Masker:
    return Masker(load_state(engine, message_id, settings), known_names=known_names(engine, settings))


def mask_and_save(engine: Engine, message_id: str, text: str, settings: Settings | None = None):
    """Mask `text` as part of the message's thread, store the updated mapping. Returns the MaskResult."""
    m = masker_for(engine, message_id, settings)
    result = m.mask(text)
    save_state(engine, message_id, m.state, settings)
    return result


def reveal(engine: Engine, message_id: str, text: str, settings: Settings | None = None) -> tuple[str, list[str]]:
    """Real values back in `text`, for the signed-in user's own screen. Tokens with no mapping stay as tokens."""
    state = load_state(engine, message_id, settings)
    if not state.items:
        return text, []
    return state.reveal(text)


def has_mapping(engine: Engine, message_id: str) -> bool:
    with engine.connect() as c:
        return c.execute(select(db.pseudonym_mappings.c.message_id)
                         .where(db.pseudonym_mappings.c.message_id == message_id)).first() is not None


def purge_third_party(engine: Engine, now: datetime | None = None) -> dict[str, int]:
    """The 7-day job (runs inside /tasks/sweep). Safe to run twice: the second run finds nothing."""
    now = now or _utcnow()
    mr, pm = db.message_records, db.pseudonym_mappings
    due_text = or_(
        and_(mr.c.incoming_text_expires_at.is_not(None), mr.c.incoming_text_expires_at <= now),
        and_(mr.c.outcome != "waiting", mr.c.updated_at <= now - FINAL_OUTCOME_GRACE))
    with engine.begin() as c:
        ids = [r[0] for r in c.execute(select(mr.c.message_id).where(and_(mr.c.incoming_text.is_not(None), due_text)))]
        if ids:
            c.execute(update(mr).where(mr.c.message_id.in_(ids))
                      .values(incoming_text=None, incoming_text_expires_at=None))
        # mappings go with their text: for those messages, and any that outlived their own expiry
        stale = [r[0] for r in c.execute(select(pm.c.message_id).where(pm.c.expires_at <= now))]
        closed = [r[0] for r in c.execute(
            select(pm.c.message_id).select_from(pm.join(mr, mr.c.message_id == pm.c.message_id))
            .where(and_(mr.c.outcome != "waiting", mr.c.updated_at <= now - FINAL_OUTCOME_GRACE)))]
        gone = sorted(set(ids) | set(stale) | set(closed))
        maps = 0
        if gone:
            maps = c.execute(delete(pm).where(pm.c.message_id.in_(gone))).rowcount or 0
    return {"texts": len(ids), "mappings": maps, "message_ids": gone}
