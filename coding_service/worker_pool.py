"""Bounded OpenHands worker pool coordinating sessions, credentials, and sandboxes."""

from __future__ import annotations

import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

from psycopg_pool import ConnectionPool

from .config import Settings
from .credentials import CredentialStore
from .filestore import PostgresFileStore
from .sandboxes import SandboxManager


@dataclass(frozen=True)
class TurnResult:
    session_id: str
    user_id: str
    sandbox_id: str
    status: str
    event_count: int
    llm_key_source: str


class WorkerPool:
    """Runs OpenHands sessions on a bounded thread pool backed by PostgresFileStore."""

    def __init__(
        self,
        pool: ConnectionPool,
        settings: Settings,
        credentials: CredentialStore,
        sandboxes: SandboxManager,
    ) -> None:
        self.pool = pool
        self.settings = settings
        self.credentials = credentials
        self.sandboxes = sandboxes
        self._executor = ThreadPoolExecutor(max_workers=settings.worker_threads)

    def create_session(self, user_id: str, org_id: str = "") -> dict:
        effective_org = org_id or f"personal:{user_id}"
        sandbox = self.sandboxes.get_or_create(user_id, effective_org)
        session_id = uuid.uuid4()
        with self.pool.connection() as conn:
            lim = conn.execute(
                "SELECT max_sessions FROM user_limits WHERE user_id = %s",
                (user_id,),
            ).fetchone()
            max_sessions = lim[0] if lim is not None else 10
            current = conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = %s",
                (user_id,),
            ).fetchone()[0]
            if current >= max_sessions:
                raise ValueError(f"Session limit reached ({current}/{max_sessions})")

            conn.execute(
                """
                INSERT INTO sessions (session_id, user_id, org_id, sandbox_id, status, turn_count)
                VALUES (%s, %s, %s, %s, 'idle', 0)
                """,
                (session_id, user_id, effective_org, sandbox.sandbox_id),
            )
            conn.commit()
        return {
            "session_id": str(session_id),
            "user_id": user_id,
            "org_id": effective_org,
            "sandbox_id": sandbox.sandbox_id,
            "status": "idle",
            "turn_count": 0,
        }

    def list_sessions(self, user_id: str) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT session_id, user_id, sandbox_id, status, turn_count, last_error
                FROM sessions
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [
            {
                "session_id": str(r[0]),
                "user_id": r[1],
                "sandbox_id": r[2],
                "status": r[3],
                "turn_count": r[4],
                "last_error": r[5],
            }
            for r in rows
        ]

    def get_session(self, user_id: str, session_id: str) -> dict | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT session_id, user_id, sandbox_id, status, turn_count, last_error
                FROM sessions
                WHERE session_id = %s AND user_id = %s
                """,
                (uuid.UUID(session_id), user_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "session_id": str(row[0]),
            "user_id": row[1],
            "sandbox_id": row[2],
            "status": row[3],
            "turn_count": row[4],
            "last_error": row[5],
        }

    def submit_turn(self, user_id: str, session_id: str, prompt: str) -> Future[TurnResult]:
        return self._executor.submit(self._run_turn, user_id, session_id, prompt)

    def run_turn(self, user_id: str, session_id: str, prompt: str) -> TurnResult:
        return self.submit_turn(user_id, session_id, prompt).result()

    def _resolve_llm_key(self, user_id: str) -> tuple[str, str]:
        secret = self.credentials.get_secret(user_id, "llm")
        if secret and secret.get("api_key"):
            return secret["api_key"], "user_vault"
        return self.settings.llm_default_api_key, "service_default"

    def _run_turn(self, user_id: str, session_id: str, prompt: str) -> TurnResult:
        from openhands.sdk import LLM, Agent, Tool
        from openhands.sdk.conversation.impl.local_conversation import LocalConversation

        from . import tools as svc_tools

        session = self.get_session(user_id, session_id)
        if session is None:
            raise PermissionError(f"Session {session_id} not found for user {user_id}")

        sandbox_record = self.sandboxes.get_or_create(user_id)
        backend = self.sandboxes.get_backend(sandbox_record)
        api_key, key_source = self._resolve_llm_key(user_id)

        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE sessions SET status = 'running', updated_at = now() WHERE session_id = %s",
                (uuid.UUID(session_id),),
            )
            conn.commit()

        store = PostgresFileStore(session_id, self.pool)
        svc_tools.bind_turn_sandbox(backend)
        try:
            llm_kwargs: dict = {
                "model": self.settings.llm_model,
                "api_key": api_key,
            }
            if self.settings.llm_base_url:
                llm_kwargs["base_url"] = self.settings.llm_base_url

            agent = Agent(
                llm=LLM(**llm_kwargs),
                tools=[
                    Tool(name="sandbox_write"),
                    Tool(name="sandbox_run"),
                ],
            )
            conv = LocalConversation(
                agent=agent,
                workspace=backend.root,
                conversation_id=uuid.UUID(session_id),
                file_store=store,
                visualizer=None,
            )
            conv.send_message(prompt)
            conv.run()
            event_count = len(conv.state.events)

            with self.pool.connection() as conn:
                conn.execute(
                    """
                    UPDATE sessions
                    SET status = 'idle', turn_count = turn_count + 1, last_error = NULL, updated_at = now()
                    WHERE session_id = %s
                    """,
                    (uuid.UUID(session_id),),
                )
                conn.commit()

            return TurnResult(
                session_id=session_id,
                user_id=user_id,
                sandbox_id=sandbox_record.sandbox_id,
                status="idle",
                event_count=event_count,
                llm_key_source=key_source,
            )
        except Exception as exc:  # noqa: BLE001
            with self.pool.connection() as conn:
                conn.execute(
                    """
                    UPDATE sessions
                    SET status = 'failed', last_error = %s, updated_at = now()
                    WHERE session_id = %s
                    """,
                    (f"{type(exc).__name__}: {exc}", uuid.UUID(session_id)),
                )
                conn.commit()
            raise
        finally:
            svc_tools.bind_turn_sandbox(None)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True)
