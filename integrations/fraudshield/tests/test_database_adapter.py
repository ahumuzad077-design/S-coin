import sqlite3
import sys
import types

import pytest

from app.core.database import (
    AdapterConnection,
    AdapterCursor,
    CompatRow,
    _translate_qmarks,
    is_postgres_url,
    open_postgres_compat,
)


class FakeCursor:
    def __init__(self, *, description=None, rows=(), rowcount=1):
        self.description = description
        self.rows = list(rows)
        self.rowcount = rowcount
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return self

    def executemany(self, sql, params):
        self.calls.append((sql, list(params)))
        return self

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class FakeRawConnection:
    def __init__(self, cursors=None):
        self.cursors = list(cursors or [])
        self.commits = self.rollbacks = self.closes = 0

    def cursor(self):
        return self.cursors.pop(0)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1


def test_postgres_url_detection():
    assert is_postgres_url("postgres://user:pass@host/db")
    assert is_postgres_url(" PostgreSQL://host/db ")
    assert not is_postgres_url("sqlite:///tmp/app.db")
    assert not is_postgres_url(None)


def test_qmark_translation_ignores_strings_and_comments():
    sql = "SELECT ?, '?', \"?\", `?`, [?], $$?$$ -- ?\n/* ? */ WHERE x=?"
    assert _translate_qmarks(sql) == (
        "SELECT %s, '?', \"?\", `?`, [?], $$?$$ -- ?\n/* ? */ WHERE x=%s"
    )


def test_row_supports_index_mapping_keys_and_dict():
    row = CompatRow((42, "Ada"), ("id", "name"))
    assert row[0] == 42
    assert row["name"] == "Ada"
    assert tuple(row.keys()) == ("id", "name")
    assert dict(row) == {"id": 42, "name": "Ada"}


def test_execute_begin_translation_and_rowcount():
    raw_cursor = FakeCursor(rowcount=3)
    cursor = AdapterCursor(raw_cursor)
    assert cursor.execute(" BEGIN IMMEDIATE ").rowcount == 3
    assert raw_cursor.calls == [("BEGIN ", None)]


def test_pragmas_are_safe_no_ops():
    raw = FakeCursor(rowcount=99)
    cursor = AdapterCursor(raw).execute("PRAGMA foreign_keys=ON")
    assert cursor.rowcount == 0
    assert cursor.fetchone() is None
    assert cursor.fetchall() == []
    assert raw.calls == []


def test_transaction_state_tracks_commit_and_rollback():
    raw = FakeRawConnection([FakeCursor(), FakeCursor(), FakeCursor()])
    connection = AdapterConnection(raw)
    assert connection.in_transaction is False
    connection.execute("SELECT 1")
    assert connection.in_transaction is True
    connection.commit()
    assert connection.in_transaction is False
    connection.execute("UPDATE t SET x=?", (1,))
    connection.rollback()
    assert connection.in_transaction is False
    assert raw.commits == 1 and raw.rollbacks == 1


def test_result_fetches_wrapped_rows():
    cur = AdapterCursor(FakeCursor(
        description=[("id",), ("name",)], rows=[(7, "Lee"), (8, "Kim")]
    ))
    cur.execute("SELECT id, name FROM t")
    assert cur.fetchone()["name"] == "Lee"
    assert [r[0] for r in cur.fetchall()] == [8]


def test_integrity_error_translated_to_sqlite(monkeypatch):
    class FakeIntegrityError(Exception):
        pass

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(IntegrityError=FakeIntegrityError))

    class RaisingCursor(FakeCursor):
        def execute(self, sql, params=None):
            raise FakeIntegrityError("constraint violation")

    with pytest.raises(sqlite3.IntegrityError, match="constraint violation"):
        AdapterCursor(RaisingCursor()).execute("INSERT INTO t VALUES (?)", (1,))


def test_tenant_store_requires_postgres_in_production(monkeypatch):
    from app.core.tenant_store import TenantDataStore
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRAUDSHIELD_ENV", "production")
    with pytest.raises(RuntimeError, match="Secure database configuration") as exc:
        TenantDataStore()
    assert "DATABASE_URL" not in str(exc.value)


def test_tenant_store_captures_environment_and_uses_postgres(monkeypatch):
    from app.core import tenant_store as module
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@db.example/db?connect_timeout=30")
    monkeypatch.setenv("FRAUDSHIELD_ENV", "staging")
    called = []
    monkeypatch.setattr(module, "open_postgres_compat", lambda url: called.append(url) or "connection")
    store = module.TenantDataStore()
    monkeypatch.setenv("DATABASE_URL", "postgresql://changed/db")
    assert store.is_postgres is True
    assert store.environment == "staging"
    assert store.connect() == "connection"
    assert "secret@db.example" in called[0]
    assert "connect_timeout=5" in called[0]
    assert "secret" not in repr(store)


def test_adapter_receives_bounded_connection_timeout(monkeypatch):
    calls = []
    raw = FakeRawConnection()
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda *args, **kwargs: calls.append((args, kwargs)) or raw),
    )
    connection = open_postgres_compat("postgresql://u:p@db/d?connect_timeout=5")
    assert isinstance(connection, AdapterConnection)
    assert calls == [(("postgresql://u:p@db/d?connect_timeout=5",), {"row_factory": None})]


def test_tenant_store_sanitizes_postgres_connect_failure(monkeypatch):
    from app.core import tenant_store as module
    secret = "postgresql://user:TOPSECRET@db.example/db"
    monkeypatch.setenv("DATABASE_URL", secret)
    monkeypatch.setenv("FRAUDSHIELD_ENV", "development")
    monkeypatch.setattr(module, "open_postgres_compat", lambda _url: (_ for _ in ()).throw(OSError(secret)))
    store = module.TenantDataStore()
    with pytest.raises(RuntimeError, match="PostgreSQL connection failed") as exc:
        store.connect()
    assert "TOPSECRET" not in str(exc.value)


def test_postgres_initialize_calls_migrations_once_without_sqlite(monkeypatch):
    from app.core import tenant_store as module
    import scripts.migrate_postgres as migration_runner
    secret = "postgresql://user:secret@db.example/db"
    monkeypatch.setenv("DATABASE_URL", secret)
    monkeypatch.setenv("FRAUDSHIELD_ENV", "development")
    calls = []
    monkeypatch.setattr(migration_runner, "apply_migrations", lambda url: calls.append(url))
    monkeypatch.setattr(module.sqlite3, "connect", lambda *_a, **_kw: pytest.fail("SQLite must not be opened"))
    store = module.TenantDataStore()
    store.initialize()
    store.initialize()
    assert calls == [secret]
    assert store.is_postgres


def test_tenant_store_sqlite_fallback_unchanged(monkeypatch, tmp_path):
    from app.core.tenant_store import TenantDataStore
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRAUDSHIELD_ENV", "development")
    path = tmp_path / "sqlite-fallback.db"
    store = TenantDataStore(path)
    assert not store.is_postgres
    store.initialize()
    connection = store.connect()
    try:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='enterprise_tenants'"
        ).fetchone() is not None
    finally:
        connection.close()


def test_explicit_nonproduction_path_isolates_sqlite_from_ambient_database_url(monkeypatch, tmp_path):
    from app.core.tenant_store import TenantDataStore
    monkeypatch.setenv("FRAUDSHIELD_ENV", "staging")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@shared.example/production")
    store = TenantDataStore(tmp_path / "isolated.db")
    assert not store.is_postgres
    assert store.database_path.endswith("isolated.db")
