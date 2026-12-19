"""Minimal end-to-end PoC: Fake LLM -> OpenHands SDK -> Sandbox (local or OpenSandbox).

Usage:
  # Fast smoke test (no Docker needed, uses isolated temp dir):
  python poc/run_poc.py --backend local

  # Full OpenSandbox test (requires running opensandbox-server + `pip install opensandbox`):
  python poc/run_poc.py --backend opensandbox --sandbox-domain 127.0.0.1:8090
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running directly as `python poc/run_poc.py`
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_llm import start_fake_llm_in_thread
from sandbox_backend import create_backend


def run_with_openhands(base_url: str, backend_mode: str, sandbox_domain: str | None) -> None:
    from openhands.sdk import LLM, Agent, Conversation, Tool
    import sandbox_tools  # noqa: F401 - triggers register_tool()

    backend_kwargs = {}
    if backend_mode == "opensandbox" and sandbox_domain:
        backend_kwargs["domain"] = sandbox_domain

    backend = create_backend(backend_mode, **backend_kwargs)
    sandbox_tools.set_active_backend(backend)
    try:
        llm = LLM(
            model="openai/fake-coder",
            api_key="fake-key",
            base_url=base_url,
        )
        agent = Agent(
            llm=llm,
            tools=[
                Tool(name="sandbox_write"),
                Tool(name="sandbox_run"),
            ],
        )
        workspace = str(getattr(backend, "root", "/workspace"))
        conversation = Conversation(agent=agent, workspace=workspace)
        conversation.send_message("Create hello.py and run it inside the sandbox.")
        conversation.run()
        print("[poc] Conversation finished.")
    finally:
        backend.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run FakeLLM + OpenHands + Sandbox PoC.")
    parser.add_argument("--backend", choices=["local", "opensandbox"], default="local")
    parser.add_argument("--sandbox-domain", default=None, help="e.g. 127.0.0.1:8090 for OpenSandbox")
    parser.add_argument("--llm-url", default=None, help="Use an external Fake LLM URL instead of in-process")
    args = parser.parse_args()

    server = None
    if args.llm_url:
        base_url = args.llm_url.rstrip("/")
    else:
        server, port = start_fake_llm_in_thread()
        base_url = f"http://127.0.0.1:{port}/v1"
        print(f"[poc] Started in-process Fake LLM at {base_url}")

    try:
        run_with_openhands(base_url, args.backend, args.sandbox_domain)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
