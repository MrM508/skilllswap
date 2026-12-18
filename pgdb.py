"""Native PostgreSQL connection helpers for SkillSwap (psycopg2)."""
import os
import psycopg2

Error = psycopg2.Error
DatabaseError = psycopg2.DatabaseError
OperationalError = psycopg2.OperationalError
IntegrityError = psycopg2.IntegrityError


class HybridRow(dict):
    """Mapping row with SQLite-like integer indexing for existing app templates."""
    def __init__(self, columns, values):
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class PostgreSQLCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def _row(self, values):
        if values is None:
            return None
        columns = [d[0] for d in self._cursor.description] if self._cursor.description else []
        return HybridRow(columns, values)

    def fetchone(self):
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield self._row(row)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class PostgreSQLConnection:
    """Thin connection facade; SQL is passed unchanged to PostgreSQL.

    Use PostgreSQL placeholders (%s), PostgreSQL DDL and PostgreSQL SQL syntax.
    """
    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql, params=None):
        cur = self._raw.cursor()
        cur.execute(sql, params)
        return PostgreSQLCursor(cur)

    def execute_script(self, sql_script):
        # Used only for static DDL scripts without parameters.
        cur = self._raw.cursor()
        try:
            cur.execute(sql_script)
        finally:
            cur.close()

    def cursor(self):
        return PostgreSQLCursor(self._raw.cursor())

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        return self._raw.close()

    def __getattr__(self, name):
        return getattr(self._raw, name)


def connect(database_url=None, timeout=15):
    dsn = database_url or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL environment variable is required")
    raw = psycopg2.connect(dsn, connect_timeout=max(1, int(timeout)))
    raw.autocommit = False
    return PostgreSQLConnection(raw)
