"""End-to-end Postgres durability test for OpenHands SDK.

1. Worker 1 runs a session backed by `PostgresFileStore` (zero local persistence files).
2. Prints the rows stored in Postgres `openhands_files`.
3. Worker 2 starts fresh with the same `conversation_id` + a new `PostgresFileStore`,
   verifies the full event log is restored from Postgres, and runs a follow-up turn.
"""

from __future__ import annotations

import logging
import os
import sys
import uuid
import warnings
from pathlib import Path

os.environ["OPENHANDS_SUPPRESS_BANNER"] = "1"
warnings.filterwarnings("ignore", category=UserWarning)
logging.disable(logging.WARNING)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from psycopg_pool import ConnectionPool

from fake_llm import start_fake_llm_in_thread
from pg_filestore import PostgresFileStore
from sandbox_backend import LocalTempBackend

DSN = os.getenv("OPENHANDS_PG_DSN", "postgresql://postgres@127.0.0.1:5432/openhands_poc")


def _make_agent(base_url: str):
    from openhands.sdk import LLM, Agent, Tool
    import sandbox_tools  # noqa: F401 - registers tools

    llm = LLM(model="openai/fake-coder", api_key="fake-key", base_url=base_url)
    return Agent(llm=llm, tools=[Tool(name="sandbox_write"), Tool(name="sandbox_run")])


def _inspect_pg(pool: ConnectionPool, session_id: str) -> list[tuple[str, int]]:
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT path, octet_length(content)
            FROM openhands_files
            WHERE session_id = %s
            ORDER BY path
            """,
            (session_id,),
        ).fetchall()
    return [(r[0], r[1]) for r in rows]


def main() -> None:
    import sandbox_tools
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation

    session_id = uuid.uuid4()
    print(f"[pg-test] DSN={DSN}")
    print(f"[pg-test] session_id={session_id}")

    server, port = start_fake_llm_in_thread(quiet=True)
    base_url = f"http://127.0.0.1:{port}/v1"

    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=5, open=True)
    PostgresFileStore.ensure_schema(pool)

    backend = LocalTempBackend()
    sandbox_tools.set_active_backend(backend)
    try:
        # --- Worker 1: run initial 3-turn session ---
        store1 = PostgresFileStore(str(session_id), pool)
        conv1 = LocalConversation(
            agent=_make_agent(base_url),
            workspace=str(backend.root),
            conversation_id=session_id,
            file_store=store1,
            visualizer=None,
        )
        conv1.send_message("Create hello.py and run it.")
        conv1.run()
        worker1_events = len(conv1.state.events)
        del conv1, store1

        rows_after_w1 = _inspect_pg(pool, str(session_id))
        print(f"[worker-1] finished: events={worker1_events}, pg_rows={len(rows_after_w1)}")
        for path, nbytes in rows_after_w1:
            print(f"   {path} ({nbytes} bytes)")

        # --- Worker 2: resume same session purely from Postgres ---
        store2 = PostgresFileStore(str(session_id), pool)
        conv2 = LocalConversation(
            agent=_make_agent(base_url),
            workspace=str(backend.root),
            conversation_id=session_id,
            file_store=store2,
            visualizer=None,
        )
        restored_events = len(conv2.state.events)
        print(f"[worker-2] restored from Postgres: events={restored_events}")
        assert restored_events == worker1_events, (
            f"Expected {worker1_events} restored events, got {restored_events}"
        )

        # Send a follow-up turn on the resumed session
        conv2.send_message("Summarize what you ran.")
        conv2.run()
        after_followup_events = len(conv2.state.events)
        rows_after_w2 = _inspect_pg(pool, str(session_id))
        print(
            f"[worker-2] follow-up done: events={after_followup_events} "
            f"(+{after_followup_events - restored_events}), pg_rows={len(rows_after_w2)}"
        )
        assert after_followup_events > restored_events, "Follow-up turn did not persist new events"
        print("[pg-test] PASS: full Worker-1 -> Postgres -> Worker-2 resume verified!")
    finally:
        sandbox_tools.set_active_backend(None)
        backend.close()
        pool.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
