"""Custom OpenHands SDK tools wired to any `SandboxBackend` (thread-safe for concurrent sessions)."""

from __future__ import annotations

import threading

from pydantic import Field

from openhands.sdk import Action, Observation, ToolDefinition
from openhands.sdk.tool import ToolExecutor, register_tool

from sandbox_backend import SandboxBackend

_LOCAL = threading.local()
_DEFAULT_BACKEND: SandboxBackend | None = None


def set_active_backend(backend: SandboxBackend | None, *, default: bool = False) -> None:
    """Bind a sandbox backend to the current thread (and optionally as process default)."""
    global _DEFAULT_BACKEND
    _LOCAL.backend = backend
    if default:
        _DEFAULT_BACKEND = backend


def _get_backend() -> SandboxBackend:
    backend = getattr(_LOCAL, "backend", None) or _DEFAULT_BACKEND
    if backend is None:
        raise RuntimeError("No active SandboxBackend configured. Call set_active_backend() first.")
    return backend


# --- sandbox_write ---


class SandboxWriteAction(Action):
    path: str = Field(description="Relative or absolute file path inside the sandbox.")
    content: str = Field(description="Text content to write to the file.")


class SandboxWriteObservation(Observation):
    written_path: str = Field(description="Resolved path written inside the sandbox.")


class SandboxWriteExecutor(ToolExecutor[SandboxWriteAction, SandboxWriteObservation]):
    def __call__(self, action: SandboxWriteAction, conversation=None) -> SandboxWriteObservation:
        written = _get_backend().write_file(action.path, action.content)
        return SandboxWriteObservation.from_text(
            f"Wrote {written}",
            written_path=written,
        )


class SandboxWriteTool(ToolDefinition[SandboxWriteAction, SandboxWriteObservation]):
    @classmethod
    def create(cls, conv_state=None, **params):
        return [
            cls(
                name="sandbox_write",
                action_type=SandboxWriteAction,
                observation_type=SandboxWriteObservation,
                executor=SandboxWriteExecutor(),
                description="Write a text file inside the isolated sandbox workspace.",
            )
        ]


# --- sandbox_run ---


class SandboxRunAction(Action):
    command: str = Field(description="Shell command to execute inside the sandbox.")


class SandboxRunObservation(Observation):
    stdout: str = Field(description="Standard output from the command.")
    stderr: str = Field(description="Standard error from the command.")
    exit_code: int = Field(description="Process exit code.")


class SandboxRunExecutor(ToolExecutor[SandboxRunAction, SandboxRunObservation]):
    def __call__(self, action: SandboxRunAction, conversation=None) -> SandboxRunObservation:
        result = _get_backend().run_command(action.command)
        text = f"exit_code={result.exit_code}\nstdout:\n{result.stdout}"
        if result.stderr:
            text += f"\nstderr:\n{result.stderr}"
        return SandboxRunObservation.from_text(
            text,
            is_error=result.exit_code != 0,
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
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
                description="Run a shell command inside the isolated sandbox workspace.",
            )
        ]


register_tool("sandbox_write", SandboxWriteTool)
register_tool("sandbox_run", SandboxRunTool)
