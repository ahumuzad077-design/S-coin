from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import psycopg


ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = ROOT / "migrations" / "postgres"
DATABASE_URL_ENV = "FRAUDSHIELD_POSTGRES_MIGRATION_URL"
POSTGRES_SCHEMES = {"postgres", "postgresql"}
MIGRATION_LOCK_KEY = 741_902_611_450_301


def _validate_database_url(database_url: str) -> str:
    value = database_url.strip()
    if not value:
        raise ValueError("A PostgreSQL database URL is required")
    if urlsplit(value).scheme.lower() not in POSTGRES_SCHEMES:
        raise ValueError("The migration runner accepts PostgreSQL URLs only")
    return value


def _version_from_path(path: Path) -> int:
    match = re.match(r"^(?P<version>[0-9]{4,})_", path.name)
    if not match:
        raise ValueError(f"Migration filename must start with a numeric version: {path.name}")
    return int(match.group("version"))


def _split_sql_statements(script: str) -> list[str]:
    """Split the project's static DDL migrations into executable statements.

    Migration files are intentionally limited to ordinary CREATE/ALTER/INDEX
    statements. Do not put PL/pgSQL blocks or semicolons inside string literals
    in these files; introduce a proper SQL parser before adding those features.
    """
    return [statement.strip() for statement in script.split(";") if statement.strip()]


def apply_migrations(database_url: str | None = None) -> list[str]:
    """Apply unapplied PostgreSQL schema migrations and return their names.

    All pending migrations in one invocation run inside a single transaction.
    A PostgreSQL transaction-scoped advisory lock prevents two deploy processes
    from applying the same migration concurrently.
    """
    configured_url = database_url or os.getenv(DATABASE_URL_ENV, "")
    url = _validate_database_url(configured_url)
    migration_files = sorted(MIGRATIONS_DIR.glob("[0-9]*_*.sql"))
    if not migration_files:
        raise RuntimeError(f"No PostgreSQL migrations found in {MIGRATIONS_DIR}")

    connection = psycopg.connect(url, connect_timeout=10)
    applied: list[str] = []
    try:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS fraudshield_schema_migrations (
                    version BIGINT PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            for migration_path in migration_files:
                version = _version_from_path(migration_path)
                exists = connection.execute(
                    "SELECT 1 FROM fraudshield_schema_migrations WHERE version=%s",
                    (version,),
                ).fetchone()
                if exists:
                    continue

                script = migration_path.read_text(encoding="utf-8")
                for statement in _split_sql_statements(script):
                    connection.execute(statement)
                connection.execute(
                    """
                    INSERT INTO fraudshield_schema_migrations(version, name)
                    VALUES (%s, %s)
                    """,
                    (version, migration_path.stem),
                )
                applied.append(migration_path.stem)
    finally:
        connection.close()

    return applied


def main() -> int:
    try:
        applied = apply_migrations()
    except (ValueError, psycopg.Error, OSError, RuntimeError) as exc:
        # Never print the DSN: it can contain database credentials.
        raise SystemExit(f"PostgreSQL migration failed: {type(exc).__name__}: {exc}") from None

    if applied:
        print("Applied PostgreSQL migrations: " + ", ".join(applied))
    else:
        print("PostgreSQL schema is already up to date.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
