"""Drop-in Postgres `FileStore` matching OpenHands `LocalFileStore`/`InMemoryFileStore`.

Implements the exact `openhands.sdk.io.base.FileStore` contract:
- Stores each session's `base_state.json` and append-only `EventLog` entries in
  `openhands_files (session_id, path, content, updated_at)`.
- `list(path)` returns full prefixed entries (S3-consistent, matching built-ins).
- `lock(path, timeout)` uses Postgres transaction-scoped advisory locks
  (`pg_advisory_xact_lock`), raises `TimeoutError` on timeout, and binds the
  held connection to thread-local storage so nested `read`/`write`/`list`/
  `delete`/`exists` calls reuse the same connection (no pool self-deadlock).
- Rejects path-escape attempts with `ValueError`, matching `LocalFileStore`.
"""

from __future__ import annotations

import hashlib
import posixpath
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from openhands.sdk.io.base import FileStore
from openhands.sdk.logger import get_logger
from psycopg_pool import ConnectionPool

logger = get_logger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS openhands_files (
    session_id  TEXT        NOT NULL,
    path        TEXT        NOT NULL,
    content     BYTEA       NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, path)
);
"""


def _normalize_path(path: str) -> str:
    """Normalize a virtual store path and reject escapes outside the session root."""
    cleaned = path.replace("\\", "/").strip()
    if cleaned.startswith("/"):
        cleaned = cleaned[1:]
    if not cleaned or cleaned == ".":
        return ""
    norm = posixpath.normpath(cleaned)
    if norm == ".." or norm.startswith("../"):
        raise ValueError(f"path escapes filestore root: {path}")
    return "" if norm == "." else norm


def _advisory_key(session_id: str, path: str) -> int:
    digest = hashlib.blake2b(f"{session_id}:{path}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


class PostgresFileStore(FileStore):
    """Thread-safe, multi-worker Postgres implementation of OpenHands `FileStore`."""

    session_id: str
    pool: ConnectionPool

    def __init__(self, session_id: str, pool: ConnectionPool) -> None:
        self.session_id = str(session_id)
        self.pool = pool
        self._local = threading.local()

    @staticmethod
    def ensure_schema(pool: ConnectionPool) -> None:
        with pool.connection() as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()

    @contextmanager
    def _conn(self) -> Iterator[tuple[psycopg.Connection, bool]]:
        """Yield `(conn, owned)` — reuses the lock's connection when already inside `lock()`."""
        locked_conn = getattr(self._local, "conn", None)
        if locked_conn is not None:
            yield locked_conn, False
            return
        with self.pool.connection() as conn:
            yield conn, True

    def write(self, path: str, contents: str | bytes) -> None:
        key = _normalize_path(path)
        raw = contents.encode("utf-8") if isinstance(contents, str) else bytes(contents)
        with self._conn() as (conn, owned):
            conn.execute(
                """
                INSERT INTO openhands_files (session_id, path, content, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (session_id, path)
                DO UPDATE SET content = EXCLUDED.content, updated_at = now()
                """,
                (self.session_id, key, raw),
            )
            if owned:
                conn.commit()

    def read(self, path: str) -> str:
        key = _normalize_path(path)
        with self._conn() as (conn, _):
            row = conn.execute(
                "SELECT content FROM openhands_files WHERE session_id = %s AND path = %s",
                (self.session_id, key),
            ).fetchone()
        if row is None:
            raise FileNotFoundError(path)
        return bytes(row[0]).decode("utf-8")

    def list(self, path: str) -> list[str]:
        prefix = _normalize_path(path)
        with self._conn() as (conn, _):
            exact = conn.execute(
                "SELECT 1 FROM openhands_files WHERE session_id = %s AND path = %s",
                (self.session_id, prefix),
            ).fetchone()
            if exact is not None:
                return [path]

            like_prefix = f"{prefix}/%" if prefix else "%"
            rows = conn.execute(
                "SELECT path FROM openhands_files WHERE session_id = %s AND path LIKE %s ORDER BY path",
                (self.session_id, like_prefix),
            ).fetchall()

        entries: list[str] = []
        seen: set[str] = set()
        cut = len(prefix) + 1 if prefix else 0
        for (full_path,) in rows:
            rel = full_path[cut:]
            if not rel:
                continue
            head, *rest = rel.split("/", 1)
            entry = f"{prefix}/{head}" if prefix else head
            if rest:
                entry += "/"
            if entry not in seen:
                seen.add(entry)
                entries.append(entry)
        return entries

    def delete(self, path: str) -> None:
        try:
            key = _normalize_path(path)
            with self._conn() as (conn, owned):
                if not key:
                    conn.execute(
                        "DELETE FROM openhands_files WHERE session_id = %s",
                        (self.session_id,),
                    )
                else:
                    conn.execute(
                        """
                        DELETE FROM openhands_files
                        WHERE session_id = %s AND (path = %s OR path LIKE %s)
                        """,
                        (self.session_id, key, f"{key}/%"),
                    )
                if owned:
                    conn.commit()
            logger.debug(f"Cleared postgres file store: {path}")
        except Exception as e:
            logger.error(f"Error clearing postgres file store: {e}")

    def exists(self, path: str) -> bool:
        """Check if a file or directory exists."""
        key = _normalize_path(path)
        with self._conn() as (conn, _):
            row = conn.execute(
                """
                SELECT 1 FROM openhands_files
                WHERE session_id = %s AND (path = %s OR path LIKE %s)
                LIMIT 1
                """,
                (self.session_id, key, f"{key}/%" if key else "%"),
            ).fetchone()
        return row is not None

    def get_absolute_path(self, path: str) -> str:
        """Get virtual Postgres path."""
        key = _normalize_path(path)
        return f"pg://{self.session_id}/{key}"

    @contextmanager
    def lock(self, path: str, timeout: float = 30.0) -> Iterator[None]:
        """Acquire a transaction-scoped Postgres advisory lock (reentrant per thread)."""
        key = _normalize_path(path)
        lock_id = _advisory_key(self.session_id, key)
        timeout_ms = max(1, int(timeout * 1000))

        existing_conn = getattr(self._local, "conn", None)
        if existing_conn is not None:
            # Already inside an outer lock on this thread: reuse its connection.
            try:
                existing_conn.execute(f"SET LOCAL lock_timeout = {timeout_ms}")
                existing_conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
            except psycopg.errors.LockNotAvailable as e:
                logger.error(f"Failed to acquire lock within {timeout}s: {key}")
                raise TimeoutError(f"Lock acquisition timed out: {path}") from e
            yield
            return

        with self.pool.connection() as conn:
            try:
                conn.execute(f"SET LOCAL lock_timeout = {timeout_ms}")
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
            except psycopg.errors.LockNotAvailable as e:
                conn.rollback()
                logger.error(f"Failed to acquire lock within {timeout}s: {key}")
                raise TimeoutError(f"Lock acquisition timed out: {path}") from e
            self._local.conn = conn
            try:
                yield
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._local.conn = None
