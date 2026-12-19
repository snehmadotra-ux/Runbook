# OpenHands + OpenSandbox Minimal PoC

Fastest path to test the full coding-agent loop (**Fake LLM → OpenHands SDK → Sandbox**) without spending API credits.

## Files
- [fake_llm.py](./fake_llm.py) — Zero-dependency OpenAI-compatible HTTP server (`/v1/chat/completions`, JSON + SSE streaming). Drives a 3-turn loop: `sandbox_write` → `sandbox_run` → final summary.
- [sandbox_backend.py](./sandbox_backend.py) — Swappable backend (`local` temp dir fallback or `opensandbox` SDK).
- [sandbox_tools.py](./sandbox_tools.py) — OpenHands `ToolDefinition` / `register_tool` wrappers for `sandbox_write` and `sandbox_run`.
- [run_poc.py](./run_poc.py) — Wires everything together in one command.

## 1. Install (using `uv`)

```bash
uv venv poc/.venv --python 3.12
uv pip install --python poc/.venv openhands-sdk opensandbox
```
*(Note: Python 3.12 or 3.13 is recommended for compatibility with LiteLLM/OpenHands dependencies; 3.15 may not have prebuilt wheels for all transitive deps.)*

## 2. Fast test (no Docker required)

```bash
poc/.venv/Scripts/python poc/run_poc.py --backend local
```

## 3. Full OpenSandbox test (requires Docker)

Start the OpenSandbox server:

```bash
uvx opensandbox-server init-config ~/.sandbox.toml --example
docker run -d --name opensandbox-server \
  -p 8090:8090 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v ~/.sandbox.toml:/etc/opensandbox/config.toml \
  opensandbox/server:latest
```

Then run the exact same PoC against OpenSandbox:

```bash
poc/.venv/Scripts/python poc/run_poc.py --backend opensandbox --sandbox-domain 127.0.0.1:8090
```

## 4. Run Fake LLM standalone (optional)

```bash
python poc/fake_llm.py --port 8000
# In another shell:
poc/.venv/Scripts/python poc/run_poc.py --backend local --llm-url http://127.0.0.1:8000/v1
```
