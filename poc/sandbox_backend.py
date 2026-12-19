"""Swappable sandbox backends for the OpenHands + OpenSandbox PoC.

- `LocalTempBackend`: zero-Docker isolated temp directory using subprocess.run.
- `OpenSandboxBackend`: connects to an OpenSandbox server via the `opensandbox` SDK.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass
class CommandResult:
    stdout: str
    stderr: str
    exit_code: int


class SandboxBackend(Protocol):
    def write_file(self, path: str, content: str) -> str: ...
    def run_command(self, command: str, timeout: int = 30) -> CommandResult: ...
    def close(self) -> None: ...


class LocalTempBackend:
    """Fast local fallback (no Docker required) for verifying the agent + tool loop."""

    def __init__(self, keep_files: bool = False) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="oh_local_sandbox_"))
        self.keep_files = keep_files

    def write_file(self, path: str, content: str) -> str:
        rel = Path(path.lstrip("/"))
        target = (self.root / rel).resolve()
        if not str(target).startswith(str(self.root.resolve())):
            raise ValueError(f"Path escapes sandbox root: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return str(target)

    def run_command(self, command: str, timeout: int = 30) -> CommandResult:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return CommandResult(stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode)

    def close(self) -> None:
        if not self.keep_files:
            shutil.rmtree(self.root, ignore_errors=True)


class OpenSandboxBackend:
    """Talks to a running OpenSandbox server via the official `opensandbox` Python SDK."""

    def __init__(
        self,
        runtime: str = "python:3.11",
        workdir: str = "/workspace",
        domain: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.runtime = runtime
        self.workdir = workdir.rstrip("/")
        self.domain = domain
        self.api_key = api_key
        self._loop = asyncio.new_event_loop()
        self._sandbox = None
        self._loop.run_until_complete(self._start())

    async def _start(self) -> None:
        from opensandbox import Sandbox
        from opensandbox.config import ConnectionConfig

        kwargs: dict = {}
        if self.domain or self.api_key:
            cfg_kwargs = {}
            if self.domain:
                cfg_kwargs["domain"] = self.domain
            if self.api_key:
                cfg_kwargs["api_key"] = self.api_key
            kwargs["connection_config"] = ConnectionConfig(**cfg_kwargs)

        self._sandbox = await Sandbox.create(runtime=self.runtime, **kwargs)
        await self._sandbox.commands.run(f"mkdir -p {self.workdir}")

    def _remote_path(self, path: str) -> str:
        if path.startswith("/"):
            return path
        return f"{self.workdir}/{path}"

    def write_file(self, path: str, content: str) -> str:
        remote = self._remote_path(path)
        self._loop.run_until_complete(self._sandbox.files.write(remote, content))
        return remote

    def run_command(self, command: str, timeout: int = 30) -> CommandResult:
        wrapped = f"cd {self.workdir} && {command}"
        res = self._loop.run_until_complete(self._sandbox.commands.run(wrapped))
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


def create_backend(mode: str, **kwargs) -> SandboxBackend:
    if mode == "local":
        return LocalTempBackend()
    if mode == "opensandbox":
        return OpenSandboxBackend(**kwargs)
    raise ValueError(f"Unknown backend mode: {mode!r} (expected 'local' or 'opensandbox')")
