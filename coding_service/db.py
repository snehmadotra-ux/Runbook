"""Database pool and schema bootstrap for the Coding Service."""

from __future__ import annotations

from pathlib import Path

from psycopg_pool import ConnectionPool

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def create_pool(dsn: str, min_size: int = 2, max_size: int = 20) -> ConnectionPool:
    return ConnectionPool(conninfo=dsn, min_size=min_size, max_size=max_size, open=True)


def ensure_schema(pool: ConnectionPool) -> None:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with pool.connection() as conn:
        conn.execute(sql)
        conn.commit()
