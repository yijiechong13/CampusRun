import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine


def create_database_engine() -> Engine:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env.dev")
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")

    return create_engine(database_url, pool_pre_ping=True, pool_timeout=5,
                         connect_args={"connect_timeout": 5})


def rename_legacy_table(connection, old: str, new: str) -> None:
    """Rename a table from an earlier version, with its constraints and indexes."""
    if connection.dialect.name != "postgresql":
        return
    inspector = inspect(connection)
    if not inspector.has_table(old) or inspector.has_table(new):
        return
    connection.execute(text(f'ALTER TABLE "{old}" RENAME TO "{new}"'))
    for (name,) in connection.execute(text(
            "SELECT conname FROM pg_constraint WHERE conrelid = CAST(:t AS regclass) "
            "AND conname LIKE :p"), {"t": new, "p": f"%{old}%"}).all():
        connection.execute(text(f'ALTER TABLE "{new}" RENAME CONSTRAINT "{name}" '
                                f'TO "{name.replace(old, new)}"'))
    for (name,) in connection.execute(text(
            "SELECT indexname FROM pg_indexes WHERE tablename = :t AND indexname LIKE :p"),
            {"t": new, "p": f"%{old}%"}).all():
        connection.execute(text(f'ALTER INDEX "{name}" RENAME TO "{name.replace(old, new)}"'))


SAGA_STEPS_CHANNEL = "order_saga_steps"


def install_saga_step_notify(connection) -> None:
    """Send NOTIFY when saga steps are committed, so the publisher wakes at once."""
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text(
        "CREATE OR REPLACE FUNCTION notify_order_saga_step() RETURNS trigger AS $$ "
        f"BEGIN PERFORM pg_notify('{SAGA_STEPS_CHANNEL}', ''); RETURN NULL; END; "
        "$$ LANGUAGE plpgsql"))
    connection.execute(text("DROP TRIGGER IF EXISTS order_saga_steps_notify ON order_saga_steps"))
    connection.execute(text(
        "CREATE TRIGGER order_saga_steps_notify AFTER INSERT ON order_saga_steps "
        "FOR EACH STATEMENT EXECUTE FUNCTION notify_order_saga_step()"))
