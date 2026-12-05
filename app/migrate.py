"""Bring the database to the newest schema and run the data jobs. Run on every deploy (the app also does it at start):
    python -m app.migrate
Same as `alembic upgrade head` plus the one-off data jobs in app/migrations.py."""
from app import db, dbmigrations

if __name__ == "__main__":
    result = db.init_db(raise_migration_errors=True)
    print("schema:", result["schema"], "(head is", dbmigrations.head_revision() + ")")
    print("tables ready:", ", ".join(sorted(db.metadata.tables)))
    print("data jobs:", {k: v for k, v in result.items() if k != "schema"})
