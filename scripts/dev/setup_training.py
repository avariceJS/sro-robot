"""Provision a separate, local-only Office practice database without copying office data."""
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from app import training
from app.db.base import engine
from app.settings import settings
from sro_robot.config import _secure_private_directory


def initialize_records(conn, database: str):
    """Install practice receipts and disjoint identifiers after Office migrations."""
    if conn.scalar(text("SELECT current_database()")) != database or not database.startswith("office_test_"):
        raise RuntimeError("Training database mismatch")
    if not conn.scalar(text("SELECT to_regclass('public.training_record')")):
        for table in ("task", "debtor_card_draft", "assignment_draft", "intake_operation"):
            conn.execute(text("SELECT setval(pg_get_serial_sequence(:table,'id'), :start, false)"),
                         {"table": table, "start": training.OFFSET + 1})
        conn.exec_driver_sql("""
            CREATE TABLE training_record (
                id serial PRIMARY KEY,
                kind text NOT NULL CHECK (kind IN ('card','assignment')),
                source_id integer NOT NULL,
                version integer NOT NULL,
                actor integer NOT NULL REFERENCES "user"(id),
                title text NOT NULL,
                data jsonb NOT NULL,
                saved_at timestamptz NOT NULL DEFAULT now(),
                UNIQUE (kind, source_id, version)
            )
        """)


def main():
    if not settings.debug:
        raise RuntimeError("Local setup requires debug mode")
    url = training.database_url()
    folder = training.directory()
    _secure_private_directory(folder)
    admin = create_engine(engine.url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        if conn.scalar(text("SELECT current_database()")) == url.database:
            raise RuntimeError("The training database must be separate")
        exists = conn.scalar(text("SELECT 1 FROM pg_database WHERE datname=:name"), {"name": url.database})
        if not exists:
            # The name contains only a fixed prefix and a hex digest.
            conn.exec_driver_sql(f'CREATE DATABASE "{url.database}" TEMPLATE template0')
        elif not (folder / ".provisioned").is_file():
            raise RuntimeError("Refusing to adopt an unrelated database")
    (folder / ".provisioned").touch(mode=0o600)
    env = dict(os.environ, DATABASE_URL=url.render_as_string(hide_password=False),
               MIGRATION_DATABASE_URL=url.render_as_string(hide_password=False), SRO_UPLOAD_DIR=str(folder))
    subprocess.run([sys.executable, "-m", "app.cli", "init-db"], check=True, env=env)
    with training._engine().begin() as conn:
        initialize_records(conn, url.database)
    (folder / ".enabled").write_bytes(training.database_key())
    print("Training workspace ready")


if __name__ == "__main__":
    main()
