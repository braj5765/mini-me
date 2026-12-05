"""Backup and restore for Neon (D1b). Runs from your laptop against DATABASE_URL; the laptop's .env must hold the SAME
DATA_ENCRYPTION_KEY as Render (without it the file cannot be created or read).

  python -m scripts.backup create --out backups            # writes backups/mini-me-YYYYMMDD-HHMMSS.mmbak (encrypted)
  python -m scripts.backup verify --file backups/<file>    # decrypts and checks the row counts; changes nothing
  python -m scripts.backup restore --file backups/<file>   # into an EMPTY database (set DATABASE_URL to the target)
                                    [--replace]            # empties the backed-up tables first

Left out on purpose: the other people's text (incoming_text), the name mapping and the sender-tag labels, so a backup
never keeps what the 7-day and 30-day rules delete. See app/backup.py.
"""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from app import backup, db
from app.config import get_settings


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts.backup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create"); c.add_argument("--out", default="backups"); c.add_argument("--allow-derived-key", action="store_true")
    v = sub.add_parser("verify"); v.add_argument("--file", required=True); v.add_argument("--allow-derived-key", action="store_true")
    r = sub.add_parser("restore"); r.add_argument("--file", required=True); r.add_argument("--replace", action="store_true")
    r.add_argument("--allow-derived-key", action="store_true")
    a = p.parse_args(argv)
    settings = get_settings()
    try:
        if a.cmd == "create":
            data, header = backup.create_backup(db.get_engine(), settings, allow_derived_key=a.allow_derived_key)
            out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
            path = out / f"mini-me-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.mmbak"
            path.write_bytes(data)
            print(f"Backup written: {path} ({len(data) // 1024} KB, encrypted)")
            print("Rows:", ", ".join(f"{k} {v}" for k, v in header["tables"].items()))
            print("Left out on purpose:", ", ".join(header["excluded"]), "and the other people's text in message_records.")
        elif a.cmd == "verify":
            header = backup.verify_backup(Path(a.file).read_bytes(), settings, allow_derived_key=a.allow_derived_key)
            print(f"OK: {a.file} decrypts and every row count matches. Made {header['created_at']}, schema {header['schema_revision']}.")
            print("Rows:", ", ".join(f"{k} {v}" for k, v in header["tables"].items()))
        else:
            out = backup.restore_backup(Path(a.file).read_bytes(), db.get_engine(), settings, replace=a.replace,
                                        allow_derived_key=a.allow_derived_key)
            print("Restored:", ", ".join(f"{k} {v}" for k, v in out["restored"].items()))
    except backup.BackupError as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
