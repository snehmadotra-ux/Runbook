"""First-class OpenHands `/api/*` passthrough routes owned by `coding_service`.

Allows the OpenHands frontend (`@openhands/agent-canvas` / `@openhands/typescript-client`
v1.73.1) to talk directly to `coding_service` using its native conversation & event
contracts — while enforcing our Keycloak JWT auth, 3-role RBAC, 1-sandbox-per-user
invariant, Vault credentials, and `PostgresFileStore` durability underneath.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from psycopg_pool import ConnectionPool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import Settings
from .filestore import PostgresFileStore
from .identity import AuthenticatedUser, AuthenticationError, AuthorizationError
from .sandboxes import SandboxManager
from .worker_pool import WorkerPool


def _load_events_from_pg(pool: ConnectionPool, session_id: str) -> list[dict[str, Any]]:
    """Read persisted OpenHands EventLog JSON items in order from `openhands_files`."""
    store = PostgresFileStore(session_id, pool)
    entries = store.list("events")
    event_paths = sorted(
        p for p in entries if p.endswith(".json") and "/event-" in p
    )
    items: list[dict[str, Any]] = []
    for path in event_paths:
        try:
            items.append(json.loads(store.read(path)))
        except Exception:  # noqa: BLE001
            continue
    return items


def _serialize_conversation(row: dict[str, Any], sandbox_root: str) -> dict[str, Any]:
    """Map a `coding_service` session row to the OpenHands v1 conversation shape."""
    sid = row["session_id"]
    exec_status = {
        "idle": "idle",
        "running": "running",
        "failed": "error",
    }.get(row["status"], row["status"])
    return {
        "id": sid,
        "conversation_id": sid,
        "user_id": row["user_id"],
        "org_id": row.get("org_id", ""),
        "execution_status": exec_status,
        "status": exec_status,
        "sandbox_id": row["sandbox_id"],
        "workspace": {"kind": "LocalWorkspace", "working_dir": sandbox_root},
        "turn_count": row.get("turn_count", 0),
        "last_error": row.get("last_error"),
    }


def _extract_prompt_from_body(body: Any) -> str:
    """Accept plain `{prompt}`, `{text}`, or OpenHands `SendMessageRequest` payloads."""
    if not isinstance(body, dict):
        return ""
    for key in ("prompt", "text", "message"):
        val = body.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    content = body.get("content")
    if isinstance(content, list):
        parts = [
            c.get("text", "")
            for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        joined = "\n".join(p for p in parts if p).strip()
        if joined:
            return joined
    initial = body.get("initial_message")
    if isinstance(initial, dict):
        return _extract_prompt_from_body(initial)
    return ""


def build_openhands_routes(
    *,
    cfg: Settings,
    pool: ConnectionPool,
    sandboxes: SandboxManager,
    workers: WorkerPool,
    auth_fn: Callable[[Request, str | None], AuthenticatedUser],
    auth_error_fn: Callable[[Exception], JSONResponse],
) -> list[Route]:
    def _conv_payload(user: AuthenticatedUser, session_row: dict[str, Any]) -> dict[str, Any]:
        sbx = sandboxes.get_or_create(user.user_id, user.org_id)
        return _serialize_conversation(session_row, sbx.root_or_domain)

    # --- Server metadata / compatibility handshake ---

    async def server_info(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "version": "1.73.1",
                "sdk_version": "1.73.1",
                "runtime": "coding-service",
                "sandbox_mode": cfg.sandbox_mode,
            }
        )

    # --- Conversation list / search / create / get / delete ---

    async def list_conversations(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        ids_param = request.query_params.get("ids")
        rows = workers.list_sessions(user.user_id)
        if ids_param:
            wanted = {i.strip() for i in ids_param.split(",") if i.strip()}
            rows = [r for r in rows if r["session_id"] in wanted]
        items = [_conv_payload(user, r) for r in rows]

        # OpenHands search endpoints return `{items, next_page_id}`.
        if request.url.path.endswith("/search"):
            return JSONResponse({"items": items, "next_page_id": None})
        return JSONResponse(items)

    async def create_conversation(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}

        try:
            session = workers.create_session(user.user_id, user.org_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=429)

        prompt = _extract_prompt_from_body(body)
        if prompt:
            workers.run_turn(user.user_id, session["session_id"], prompt)
            refreshed = workers.get_session(user.user_id, session["session_id"])
            if refreshed is not None:
                session = refreshed

        return JSONResponse(_conv_payload(user, session), status_code=201)

    async def get_conversation(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        sid = request.path_params["conversation_id"]
        try:
            row = workers.get_session(user.user_id, sid)
        except ValueError:
            return JSONResponse({"error": "Invalid conversation id"}, status_code=400)
        if row is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)
        return JSONResponse(_conv_payload(user, row))

    async def delete_conversation(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        sid = request.path_params["conversation_id"]
        try:
            parsed = uuid.UUID(sid)
        except ValueError:
            return JSONResponse({"error": "Invalid conversation id"}, status_code=400)

        with pool.connection() as conn:
            deleted = conn.execute(
                "DELETE FROM sessions WHERE session_id = %s AND user_id = %s RETURNING session_id",
                (parsed, user.user_id),
            ).fetchone()
            conn.commit()
        if deleted is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)

        PostgresFileStore(sid, pool).delete("")
        return JSONResponse({"deleted": True, "id": sid})

    # --- Events (read from PostgresFileStore, post triggers OpenHands turn) ---

    async def events_count(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        sid = request.path_params["conversation_id"]
        if workers.get_session(user.user_id, sid) is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)
        items = _load_events_from_pg(pool, sid)
        return JSONResponse(len(items))

    async def events_search(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        sid = request.path_params["conversation_id"]
        if workers.get_session(user.user_id, sid) is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)

        items = _load_events_from_pg(pool, sid)
        sort_order = request.query_params.get("sort_order", "TIMESTAMP")
        if sort_order.endswith("DESC"):
            items = list(reversed(items))

        limit = min(max(int(request.query_params.get("limit", "100")), 1), 500)
        page_items = items[:limit]
        return JSONResponse({"items": page_items, "next_page_id": None})

    async def post_event(request: Request) -> JSONResponse:
        try:
            user = auth_fn(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return auth_error_fn(exc)

        sid = request.path_params["conversation_id"]
        if workers.get_session(user.user_id, sid) is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)

        body = await request.json()
        prompt = _extract_prompt_from_body(body)
        if not prompt:
            return JSONResponse({"error": "Message text is required"}, status_code=400)

        result = workers.run_turn(user.user_id, sid, prompt)
        return JSONResponse(
            {
                "id": sid,
                "status": result.status,
                "event_count": result.event_count,
                "sandbox_id": result.sandbox_id,
            }
        )

    return [
        # OpenHands server compatibility
        Route("/server_info", server_info, methods=["GET"]),
        Route("/api/server_info", server_info, methods=["GET"]),
        # OpenHands v1 app-conversations (cloud history & create)
        Route("/api/v1/app-conversations", list_conversations, methods=["GET"]),
        Route("/api/v1/app-conversations", create_conversation, methods=["POST"]),
        Route("/api/v1/app-conversations/search", list_conversations, methods=["GET"]),
        # OpenHands local/runtime conversations
        Route("/api/conversations", list_conversations, methods=["GET"]),
        Route("/api/conversations", create_conversation, methods=["POST"]),
        Route("/api/conversations/search", list_conversations, methods=["GET"]),
        Route("/api/conversations/{conversation_id}", get_conversation, methods=["GET"]),
        Route("/api/conversations/{conversation_id}", delete_conversation, methods=["DELETE"]),
        # Event history (singular cloud + plural runtime paths)
        Route("/api/v1/conversation/{conversation_id}/events/search", events_search, methods=["GET"]),
        Route("/api/conversations/{conversation_id}/events/search", events_search, methods=["GET"]),
        Route("/api/conversations/{conversation_id}/events/count", events_count, methods=["GET"]),
        Route("/api/conversations/{conversation_id}/events", post_event, methods=["POST"]),
    ]
