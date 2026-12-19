"""Starlette ASGI app exposing the Coding Service API (3-role RBAC + audit trail)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import asdict

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import Settings
from .credentials import build_credential_store
from .db import create_pool, ensure_schema
from .identity import (
    AuthenticatedUser,
    AuthenticationError,
    AuthorizationError,
    build_identity_provider,
)
from .openhands_routes import build_openhands_routes
from .sandboxes import SandboxManager
from .worker_pool import WorkerPool


def create_app(settings: Settings | None = None) -> Starlette:
    cfg = settings or Settings.from_env()
    pool = create_pool(cfg.pg_dsn, min_size=cfg.pg_pool_min, max_size=cfg.pg_pool_max)
    ensure_schema(pool)

    identity = build_identity_provider(cfg)
    credentials = build_credential_store(cfg)
    sandboxes = SandboxManager(pool, cfg)
    workers = WorkerPool(pool, cfg, credentials, sandboxes)

    def _auth(request: Request, permission: str | None = None) -> AuthenticatedUser:
        user = identity.authenticate(request.headers.get("authorization"))
        if permission is not None:
            user.require(permission)
        return user

    def _auth_error(exc: Exception) -> JSONResponse:
        code = 401 if isinstance(exc, AuthenticationError) else 403
        return JSONResponse({"error": str(exc)}, status_code=code)

    def _audit(
        actor: AuthenticatedUser,
        action: str,
        target_user_id: str | None,
        target_org_id: str | None,
        details: dict,
    ) -> None:
        with pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO admin_audit_log
                    (actor_user_id, actor_org_id, action, target_user_id, target_org_id, details)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    actor.user_id,
                    actor.org_id,
                    action,
                    target_user_id,
                    target_org_id,
                    json.dumps(details),
                ),
            )
            conn.commit()

    async def health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "identity_mode": cfg.identity_mode,
                "credential_mode": cfg.credential_mode,
                "sandbox_mode": cfg.sandbox_mode,
                "worker_threads": cfg.worker_threads,
            }
        )

    async def me(request: Request) -> JSONResponse:
        try:
            user = _auth(request)
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        return JSONResponse(
            {
                "user_id": user.user_id,
                "org_id": user.org_id,
                "email": user.email,
                "roles": list(user.roles),
                "permissions": sorted(user.permissions),
            }
        )

    async def get_sandbox(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "sandbox:self")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        record = sandboxes.get_or_create(user.user_id, user.org_id)
        return JSONResponse(asdict(record))

    async def put_credential(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "credential:self")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        provider = request.path_params["provider"]
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON object expected"}, status_code=400)
        credentials.put_secret(user.user_id, provider, {str(k): str(v) for k, v in body.items()})
        return JSONResponse({"user_id": user.user_id, "provider": provider, "stored": True})

    async def delete_credential(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "credential:self")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        provider = request.path_params["provider"]
        credentials.delete_secret(user.user_id, provider)
        return JSONResponse({"user_id": user.user_id, "provider": provider, "deleted": True})

    async def create_session(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        try:
            session = workers.create_session(user.user_id, user.org_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=429)
        return JSONResponse(session, status_code=201)

    async def list_sessions(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        return JSONResponse({"sessions": workers.list_sessions(user.user_id)})

    async def get_session(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        session = workers.get_session(user.user_id, request.path_params["session_id"])
        if session is None:
            return JSONResponse({"error": "Session not found"}, status_code=404)
        return JSONResponse(session)

    async def run_turn(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "session:use")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)
        body = await request.json()
        prompt = (body or {}).get("prompt", "").strip()
        if not prompt:
            return JSONResponse({"error": "prompt is required"}, status_code=400)
        try:
            result = workers.run_turn(user.user_id, request.path_params["session_id"], prompt)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(asdict(result))

    # --- Admin routes (org_admin scoped to own org_id; platform_admin global) ---

    async def admin_usage(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "org:usage")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)

        is_global = user.has_permission("platform:usage")
        with pool.connection() as conn:
            if is_global:
                rows = conn.execute(
                    """
                    SELECT org_id, user_id, count(*), COALESCE(sum(turn_count), 0)
                    FROM sessions
                    GROUP BY org_id, user_id
                    ORDER BY org_id, user_id
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT org_id, user_id, count(*), COALESCE(sum(turn_count), 0)
                    FROM sessions
                    WHERE org_id = %s
                    GROUP BY org_id, user_id
                    ORDER BY user_id
                    """,
                    (user.org_id,),
                ).fetchall()

        return JSONResponse(
            {
                "scope": "platform" if is_global else f"org:{user.org_id}",
                "usage": [
                    {
                        "org_id": r[0],
                        "user_id": r[1],
                        "sessions": r[2],
                        "turns": r[3],
                    }
                    for r in rows
                ],
            }
        )

    async def admin_set_limits(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "org:limits")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)

        target_user_id = request.path_params["user_id"]
        body = await request.json()
        max_sessions = int(body.get("max_sessions", 10))
        max_turns_day = int(body.get("max_turns_day", 200))
        requested_org = body.get("org_id") or user.org_id

        # org_admin may only manage limits inside their own org_id.
        if not user.has_permission("platform:limits"):
            if requested_org != user.org_id:
                return JSONResponse(
                    {"error": "org_admin can only manage limits within their own org"},
                    status_code=403,
                )
            with pool.connection() as conn:
                sbx = conn.execute(
                    "SELECT org_id FROM user_sandboxes WHERE user_id = %s",
                    (target_user_id,),
                ).fetchone()
            if sbx is not None and sbx[0] != user.org_id:
                return JSONResponse(
                    {"error": "Target user belongs to another org"},
                    status_code=403,
                )
            target_org_id = user.org_id
        else:
            target_org_id = requested_org

        with pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO user_limits (user_id, org_id, max_sessions, max_turns_day, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (user_id)
                DO UPDATE SET
                    org_id = EXCLUDED.org_id,
                    max_sessions = EXCLUDED.max_sessions,
                    max_turns_day = EXCLUDED.max_turns_day,
                    updated_at = now()
                """,
                (target_user_id, target_org_id, max_sessions, max_turns_day),
            )
            conn.commit()

        _audit(
            user,
            "limits:set",
            target_user_id,
            target_org_id,
            {"max_sessions": max_sessions, "max_turns_day": max_turns_day},
        )
        return JSONResponse(
            {
                "user_id": target_user_id,
                "org_id": target_org_id,
                "max_sessions": max_sessions,
                "max_turns_day": max_turns_day,
            }
        )

    async def admin_audit(request: Request) -> JSONResponse:
        try:
            user = _auth(request, "org:usage")
        except (AuthenticationError, AuthorizationError) as exc:
            return _auth_error(exc)

        is_global = user.has_permission("platform:usage")
        with pool.connection() as conn:
            if is_global:
                rows = conn.execute(
                    """
                    SELECT id, actor_user_id, actor_org_id, action, target_user_id, target_org_id, details, created_at
                    FROM admin_audit_log
                    ORDER BY id DESC
                    LIMIT 100
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, actor_user_id, actor_org_id, action, target_user_id, target_org_id, details, created_at
                    FROM admin_audit_log
                    WHERE actor_org_id = %s OR target_org_id = %s
                    ORDER BY id DESC
                    LIMIT 100
                    """,
                    (user.org_id, user.org_id),
                ).fetchall()

        return JSONResponse(
            {
                "events": [
                    {
                        "id": r[0],
                        "actor_user_id": r[1],
                        "actor_org_id": r[2],
                        "action": r[3],
                        "target_user_id": r[4],
                        "target_org_id": r[5],
                        "details": r[6],
                        "created_at": r[7].isoformat(),
                    }
                    for r in rows
                ]
            }
        )

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        yield
        workers.shutdown()
        sandboxes.close_all()
        pool.close()

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/me", me, methods=["GET"]),
        Route("/sandbox", get_sandbox, methods=["GET"]),
        Route("/credentials/{provider}", put_credential, methods=["PUT"]),
        Route("/credentials/{provider}", delete_credential, methods=["DELETE"]),
        Route("/sessions", create_session, methods=["POST"]),
        Route("/sessions", list_sessions, methods=["GET"]),
        Route("/sessions/{session_id}", get_session, methods=["GET"]),
        Route("/sessions/{session_id}/turns", run_turn, methods=["POST"]),
        Route("/admin/usage", admin_usage, methods=["GET"]),
        Route("/admin/users/{user_id}/limits", admin_set_limits, methods=["PUT"]),
        Route("/admin/audit", admin_audit, methods=["GET"]),
    ] + build_openhands_routes(
        cfg=cfg,
        pool=pool,
        sandboxes=sandboxes,
        workers=workers,
        auth_fn=_auth,
        auth_error_fn=_auth_error,
    )

    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
        )
    ]

    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.settings = cfg
    app.state.pool = pool
    app.state.sandboxes = sandboxes
    app.state.credentials = credentials
    app.state.workers = workers
    return app
