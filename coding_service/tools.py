"""Thread-safe OpenHands tools routed to the active turn's per-user SandboxBackend."""

from __future__ import annotations

import threading

from openhands.sdk import Action, Observation, ToolDefinition
from openhands.sdk.tool import ToolExecutor, register_tool
from pydantic import Field

from .sandboxes import SandboxBackend

_LOCAL = threading.local()


def bind_turn_sandbox(backend: SandboxBackend | None) -> None:
    """Bind the current worker thread to the authenticated user's sandbox backend."""
    _LOCAL.backend = backend


def _get_backend() -> SandboxBackend:
    backend = getattr(_LOCAL, "backend", None)
    if backend is None:
        raise RuntimeError("No sandbox backend bound to this worker thread.")
    return backend


class SandboxWriteAction(Action):
    path: str = Field(description="Relative or absolute file path inside the user's sandbox.")
    content: str = Field(description="Text content to write.")


class SandboxWriteObservation(Observation):
    written_path: str = Field(description="Resolved path written inside the sandbox.")


class SandboxWriteExecutor(ToolExecutor[SandboxWriteAction, SandboxWriteObservation]):
    def __call__(self, action: SandboxWriteAction, conversation=None) -> SandboxWriteObservation:
        written = _get_backend().write_file(action.path, action.content)
        return SandboxWriteObservation.from_text(f"Wrote {written}", written_path=written)


class SandboxWriteTool(ToolDefinition[SandboxWriteAction, SandboxWriteObservation]):
    @classmethod
    def create(cls, conv_state=None, **params):
        return [
            cls(
                name="sandbox_write",
                action_type=SandboxWriteAction,
                observation_type=SandboxWriteObservation,
                executor=SandboxWriteExecutor(),
                description="Write a text file inside the user's isolated sandbox.",
            )
        ]


class SandboxRunAction(Action):
    command: str = Field(description="Shell command to execute inside the user's sandbox.")


class SandboxRunObservation(Observation):
    stdout: str = Field(description="Command stdout.")
    stderr: str = Field(description="Command stderr.")
    exit_code: int = Field(description="Process exit code.")


class SandboxRunExecutor(ToolExecutor[SandboxRunAction, SandboxRunObservation]):
    def __call__(self, action: SandboxRunAction, conversation=None) -> SandboxRunObservation:
        res = _get_backend().run_command(action.command)
        text = f"exit_code={res.exit_code}\nstdout:\n{res.stdout}"
        if res.stderr:
            text += f"\nstderr:\n{res.stderr}"
        return SandboxRunObservation.from_text(
            text,
            is_error=res.exit_code != 0,
            stdout=res.stdout,
            stderr=res.stderr,
            exit_code=res.exit_code,
        )


class SandboxRunTool(ToolDefinition[SandboxRunAction, SandboxRunObservation]):
    @classmethod
    def create(cls, conv_state=None, **params):
        return [
            cls(
                name="sandbox_run",
                action_type=SandboxRunAction,
                observation_type=SandboxRunObservation,
                executor=SandboxRunExecutor(),
                description="Run a shell command inside the user's isolated sandbox.",
            )
        ]


register_tool("sandbox_write", SandboxWriteTool)
register_tool("sandbox_run", SandboxRunTool)
