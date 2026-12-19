"""SandboxManager enforcing the un-negotiable 1 sandbox per user rule."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from psycopg_pool import ConnectionPool

from .config import Settings


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str
    exit_code: int


@dataclass(frozen=True)
class SandboxRecord:
    user_id: str
    org_id: str
    sandbox_id: str
    backend: str
    root_or_domain: str
    status: str


class SandboxBackend(Protocol):
    root: str

    def write_file(self, path: str, content: str) -> str: ...
    def run_command(self, command: str, timeout: int = 30) -> CommandResult: ...
    def close(self) -> None: ...


class LocalDirSandbox:
    """Isolated per-user local directory backend (for dev/no-Docker hosts)."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self.root = str(self._root)

    def write_file(self, path: str, content: str) -> str:
        rel = Path(path.lstrip("/"))
        target = (self._root / rel).resolve()
        if not str(target).startswith(str(self._root)):
            raise ValueError(f"Path escapes sandbox root: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return str(target)

    def run_command(self, command: str, timeout: int = 30) -> CommandResult:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=self._root,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return CommandResult(stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode)

    def close(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)


class OpenSandboxClient:
    """Adapter around the `opensandbox` Python SDK (one remote container/VM per user)."""

    def __init__(self, domain: str, runtime: str, workdir: str = "/workspace") -> None:
        self.domain = domain
        self.runtime = runtime
        self.root = workdir.rstrip("/")
        self._loop = asyncio.new_event_loop()
        self._sandbox = None
        self._loop.run_until_complete(self._start())

    async def _start(self) -> None:
        from opensandbox import Sandbox
        from opensandbox.config import ConnectionConfig

        cfg = ConnectionConfig(domain=self.domain)
        self._sandbox = await Sandbox.create(runtime=self.runtime, connection_config=cfg)
        await self._sandbox.commands.run(f"mkdir -p {self.root}")

    def _remote_path(self, path: str) -> str:
        return path if path.startswith("/") else f"{self.root}/{path}"

    def write_file(self, path: str, content: str) -> str:
        remote = self._remote_path(path)
        self._loop.run_until_complete(self._sandbox.files.write(remote, content))
        return remote

    def run_command(self, command: str, timeout: int = 30) -> CommandResult:
        res = self._loop.run_until_complete(
            self._sandbox.commands.run(f"cd {self.root} && {command}")
        )
        return CommandResult(
            stdout=getattr(res, "stdout", "") or "",
            stderr=getattr(res, "stderr", "") or "",
            exit_code=getattr(res, "exit_code", 0) or 0,
        )

    def close(self) -> None:
        try:
            if self._sandbox is not None:
                self._loop.run_until_complete(self._sandbox.kill())
        finally:
            self._loop.close()


class SandboxManager:
    """Guarantees strict 1:1 `user_id ↔ sandbox_id` via Postgres PRIMARY KEY + row lock."""

    def __init__(self, pool: ConnectionPool, settings: Settings) -> None:
        self.pool = pool
        self.settings = settings
        self._lock = threading.Lock()
        self._handles: dict[str, SandboxBackend] = {}

    def get_or_create(self, user_id: str, org_id: str = "") -> SandboxRecord:
        effective_org = org_id or f"personal:{user_id}"
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT user_id, org_id, sandbox_id, backend, root_or_domain, status
                FROM user_sandboxes
                WHERE user_id = %s
                FOR UPDATE
                """,
                (user_id,),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE user_sandboxes SET last_active_at = now() WHERE user_id = %s",
                    (user_id,),
                )
                conn.commit()
                return SandboxRecord(*row)

            sandbox_id = f"sbx-{uuid.uuid4().hex[:12]}"
            if self.settings.sandbox_mode == "local":
                root_dir = Path(tempfile.gettempdir()) / "coding_service_sandboxes" / sandbox_id
                root_dir.mkdir(parents=True, exist_ok=True)
                root_or_domain = str(root_dir)
            elif self.settings.sandbox_mode == "opensandbox":
                root_or_domain = self.settings.opensandbox_domain
            else:
                raise ValueError(f"Unsupported sandbox_mode: {self.settings.sandbox_mode!r}")

            conn.execute(
                """
                INSERT INTO user_sandboxes (user_id, org_id, sandbox_id, backend, root_or_domain, status)
                VALUES (%s, %s, %s, %s, %s, 'ready')
                """,
                (user_id, effective_org, sandbox_id, self.settings.sandbox_mode, root_or_domain),
            )
            conn.commit()
            return SandboxRecord(
                user_id=user_id,
                org_id=effective_org,
                sandbox_id=sandbox_id,
                backend=self.settings.sandbox_mode,
                root_or_domain=root_or_domain,
                status="ready",
            )

    def get_backend(self, record: SandboxRecord) -> SandboxBackend:
        with self._lock:
            existing = self._handles.get(record.sandbox_id)
            if existing is not None:
                return existing

            if record.backend == "local":
                handle: SandboxBackend = LocalDirSandbox(Path(record.root_or_domain))
            elif record.backend == "opensandbox":
                handle = OpenSandboxClient(
                    domain=record.root_or_domain,
                    runtime=self.settings.opensandbox_runtime,
                )
            else:
                raise ValueError(f"Unsupported backend: {record.backend!r}")

            self._handles[record.sandbox_id] = handle
            return handle

    def close_all(self) -> None:
        with self._lock:
            handles = list(self._handles.values())
            self._handles.clear()
        for handle in handles:
            try:
                handle.close()
            except Exception:
                pass
