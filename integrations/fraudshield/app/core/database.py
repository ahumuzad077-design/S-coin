"""Small sqlite3-compatible connection adapter for PostgreSQL tenant-store use."""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from typing import Any


def is_postgres_url(value: object) -> bool:
    """Return whether *value* uses a PostgreSQL URL scheme."""
    return isinstance(value, str) and value.strip().lower().startswith(
        ("postgres://", "postgresql://")
    )


def _translate_qmarks(sql: str) -> str:
    """Replace SQL parameter markers outside quoted strings/comments."""
    out: list[str] = []
    i, n = 0, len(sql)
    state = "normal"
    dollar_tag = ""
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if state == "normal":
            if ch == "'":
                state = "single"
            elif ch == '"':
                state = "double"
            elif ch == "`":
                state = "backtick"
            elif ch == "[":
                state = "bracket"
            elif ch == "-" and nxt == "-":
                state = "line_comment"
                out.extend((ch, nxt)); i += 2; continue
            elif ch == "/" and nxt == "*":
                state = "block_comment"
                out.extend((ch, nxt)); i += 2; continue
            elif ch == "$":
                match = re.match(r"\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$", sql[i:])
                if match:
                    dollar_tag = match.group(0)
                    state = "dollar"
                    out.append(dollar_tag); i += len(dollar_tag); continue
            elif ch == "?":
                out.append("%s"); i += 1; continue
        elif state in ("single", "double", "backtick"):
            quote = {"single": "'", "double": '"', "backtick": "`"}[state]
            if ch == "\\" and state == "single" and nxt:
                out.extend((ch, nxt)); i += 2; continue
            if ch == quote:
                if nxt == quote:
                    out.extend((ch, nxt)); i += 2; continue
                state = "normal"
        elif state == "bracket" and ch == "]":
            if nxt == "]":
                out.extend((ch, nxt)); i += 2; continue
            state = "normal"
        elif state == "line_comment" and ch in "\r\n":
            state = "normal"
        elif state == "block_comment" and ch == "*" and nxt == "/":
            out.extend((ch, nxt)); i += 2; state = "normal"; continue
        elif state == "dollar" and sql.startswith(dollar_tag, i):
            out.append(dollar_tag); i += len(dollar_tag); state = "normal"; continue
        out.append(ch)
        i += 1
    return "".join(out)


class CompatRow(Mapping):
    """A row addressable by integer position or column name."""
    def __init__(self, values: Iterable[Any], names: Iterable[str]):
        self._values = tuple(values)
        self._names = tuple(names)
        self._index = {name: i for i, name in enumerate(self._names)}

    def __getitem__(self, key: int | str) -> Any:
        return self._values[self._index[key] if isinstance(key, str) else key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> tuple[str, ...]:
        return self._names


class AdapterCursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor
        self._no_op = False

    @property
    def rowcount(self) -> int:
        return 0 if self._no_op else self._cursor.rowcount

    @property
    def description(self) -> Any:
        return None if self._no_op else self._cursor.description

    def execute(self, operation: str, parameters: Any = None) -> "AdapterCursor":
        if operation.lstrip().upper().startswith("PRAGMA"):
            self._no_op = True
            return self
        self._no_op = False
        operation = re.sub(r"^\s*BEGIN\s+IMMEDIATE\b", "BEGIN", operation, flags=re.I)
        operation = _translate_qmarks(operation)
        try:
            if parameters is None:
                self._cursor.execute(operation)
            else:
                self._cursor.execute(operation, parameters)
        except Exception as exc:
            _translate_integrity_error(exc)
        return self

    def executemany(self, operation: str, seq_of_parameters: Iterable[Any]) -> "AdapterCursor":
        operation = re.sub(r"^\s*BEGIN\s+IMMEDIATE\b", "BEGIN", operation, flags=re.I)
        operation = _translate_qmarks(operation)
        try:
            self._cursor.executemany(operation, seq_of_parameters)
        except Exception as exc:
            _translate_integrity_error(exc)
        self._no_op = False
        return self

    def _row(self, raw: Any) -> CompatRow | None:
        if raw is None:
            return None
        desc = self._cursor.description or ()
        names = [item.name if hasattr(item, "name") else item[0] for item in desc]
        return CompatRow(raw, names)

    def fetchone(self) -> CompatRow | None:
        return None if self._no_op else self._row(self._cursor.fetchone())

    def fetchall(self) -> list[CompatRow]:
        return [] if self._no_op else [self._row(row) for row in self._cursor.fetchall()]

    def __iter__(self) -> Iterator[CompatRow]:
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row


class AdapterConnection:
    def __init__(self, connection: Any):
        self._connection = connection
        self._transaction_active = False

    @property
    def in_transaction(self) -> bool:
        info = getattr(self._connection, "info", None)
        status = getattr(info, "transaction_status", None) if info is not None else None
        if status is not None:
            status_name = getattr(status, "name", str(status)).upper()
            return status_name not in ("IDLE", "0", "TRANSACTIONSTATUS.IDLE")
        return self._transaction_active

    def cursor(self) -> AdapterCursor:
        return AdapterCursor(self._connection.cursor())

    def execute(self, operation: str, parameters: Any = None) -> AdapterCursor:
        cur = self.cursor()
        result = cur.execute(operation, parameters)
        if not operation.lstrip().upper().startswith("PRAGMA"):
            self._transaction_active = True
        return result

    def executemany(self, operation: str, seq_of_parameters: Iterable[Any]) -> AdapterCursor:
        cur = self.cursor().executemany(operation, seq_of_parameters)
        self._transaction_active = True
        return cur

    def executescript(self, script: str) -> None:
        # psycopg can execute multiple statements when sent as a single query.
        self.execute(script)

    def commit(self) -> None:
        self._connection.commit()
        self._transaction_active = False

    def rollback(self) -> None:
        self._connection.rollback()
        self._transaction_active = False

    def close(self) -> None:
        self._connection.close()


def _translate_integrity_error(exc: Exception) -> None:
    try:
        import psycopg
    except ImportError:
        raise exc
    if isinstance(exc, psycopg.IntegrityError):
        raise sqlite3.IntegrityError(str(exc)) from exc
    raise exc


def open_postgres_compat(database_url: str) -> AdapterConnection:
    """Open a psycopg 3 connection with sqlite3-style row/placeholder behavior."""
    if not is_postgres_url(database_url):
        raise ValueError("A PostgreSQL URL is required")
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("psycopg 3 is required for PostgreSQL connections") from exc
    raw = psycopg.connect(database_url, row_factory=None)
    return AdapterConnection(raw)
