# Devin-Like Coding Platform — Architecture & OpenCode Research Notes

Notes from our discussion on building a Devin-like multi-tenant coding platform using OpenCode as the agent runtime/heuristics layer.

## 1. Goal

Build a Devin-like setup where:
- Thousands of user sessions can exist and run (harness sessions → isolated sandboxes).
- Developers get full coding-agent capabilities without needing to hyper-optimize on day one.
- Reuse OpenCode's coding heuristics, tooling, and subagent behaviors rather than rebuilding them from scratch.

## 2. OpenCode Building Blocks & License

- **License:** [`anomalyco/opencode`](https://github.com/anomalyco/opencode/blob/dev/LICENSE) (formerly `sst/opencode`) is **MIT Licensed** (`Copyright (c) 2025 opencode`). Safe to use, modify, extract heuristics/prompts/patterns, and embed in commercial/closed-source products as long as the copyright and permission notice are preserved.
- **`@opencode/sdk`** (`https://opencode.ai/docs/build/sdk/`):
  - Runs OpenCode in-process in Node.js/TypeScript/Bun (also has `@opencode/sdk/effect` for Effect-native code and `@opencode/sdk/workerd` for Cloudflare Durable Objects with SQLite-backed storage).
  - Programmatic session management (`opencode.sessions.create()`, `opencode.sessions.prompt()`, event streams).
  - Acts as the **agent runtime / execution host** inside a worker or sandbox — not a multi-tenant control plane by itself.
- **`@opencode/plugin` Server Plugins** (`https://opencode.ai/docs/build/plugins/server`):
  - Run *inside* the OpenCode server (`Plugin.define({ id, setup(ctx) })`).
  - Extend it with custom tools, hooks, commands, agents, integrations, and guardrails.
  - Useful for swapping local shell/filesystem tools for remote sandbox RPC calls, enforcing limits, and forwarding events/results.

## 3. Target Architecture

```text
User API / WebSocket
        │
        ▼
  Control Plane / Wrapper Service
   - Auth, quotas, budgets, cancellation, routing
   - Postgres (source of truth: session metadata + per-session transcripts)
   - NATS JetStream (streaming event sink + fan-out + async PG writer)
        │
        ├──────────────────┬──────────────────┐
        ▼                  ▼                  ▼
   Worker Pool         Worker Pool        Worker Pool
   [OpenCode SDK]      [OpenCode SDK]     [OpenCode SDK]
   [PG Adapter]        [PG Adapter]       [PG Adapter]
   [JetStream Sink]    [JetStream Sink]   [JetStream Sink]
        │                  │                  │
        ▼                  ▼                  ▼
   Sandbox (VM/Ctr)   Sandbox (VM/Ctr)   Sandbox (VM/Ctr)
```

### Placement Options for OpenCode
- **Option A — Inside each sandbox (strongest isolation):**
  - 1 sandbox (microVM/container) = 1 OpenCode process.
  - Zero cross-tenant leakage, zero SQLite contention, zero shared memory crashes.
  - Typical active density: **1 session per sandbox** (bounded by VM RAM).
- **Option B — Decoupled harness worker pool + remote sandboxes (higher idle/active density):**
  - OpenCode runs in pooled worker processes; server plugins replace local file/shell/git tools with RPC calls to the user's remote sandbox.
  - Typical starting benchmark range: **~20–100 active sessions per worker** (start around ~25–50 and benchmark).

### Planned Durability & Event Pipeline
- **Swap SQLite for a Postgres adapter** so each session has its own durable transcript and PG is the source of truth (eliminates `SQLITE_BUSY` single-writer contention across processes).
- **Write streaming events to NATS JetStream** instead of direct per-delta Postgres writes (eliminates streaming write amplification, decouples hot path, enables fan-out to WebSockets/UI and batch PG consumers).
  - Key subjects by `session_id` (e.g., `sessions.<id>.events`) with a monotonic sequence number for ordered, idempotent replay/upsert.
  - Guard against read-your-writes lag on rehydration (e.g., if a session finishes on Worker A and resumes immediately on Worker B before the PG consumer catches up — wait on the consumer watermark for that `session_id` or read the tail from JetStream).
- **Connection pooling:** Keep a tight pool per worker or put PgBouncer in front of Postgres so scaling workers doesn't exhaust `max_connections`.

## 4. OpenCode Runtime Realities & In-Memory Blockers

OpenCode is fundamentally designed as a single-user, local-first coding agent runtime — not a stateless, ultra-thin multi-tenant loop. However, with PG durability + JetStream in place, there is **no hard-coded global concurrency cap** blocking multiple `sessionID`s from running asynchronously on one worker's event loop.

Things to be aware of in `anomalyco/opencode` when scaling concurrency per worker:

1. **`Instance.state()` per directory** (`packages/core/src/instance/`):
   - Caches state per workspace directory (used by MCP, providers, env/config, etc.).
   - Unique directory per session × 1,000 sessions multiplies cached state and retains it until disposed.
   - *Mitigation:* Reuse a shared virtual directory when sandboxes are remote (routing tools by `sessionID`), or explicitly dispose instances when sessions finish.
2. **Per-session serialization (`SessionRunCoordinator` / `session.lock`):**
   - Turns are serialized *per session* (one active turn at a time per `sessionID`), which is expected. Different `sessionID`s run concurrently.
3. **Unbounded delta accumulation & subagent retention:**
   - Known memory issues in `anomalyco/opencode` (tracked in memory megathreads like `#20695`): `event-reducer.ts` accumulating streaming part deltas without caps, and subagent sessions retaining message histories, tool buffers, and event listeners after completion.
   - *Mitigation:* Cap tool/delta sizes and evict/clean up subagent references after task completion.
4. **Event bus / SSE listener & timer leaks:**
   - `Bus.subscribeAll` listeners, `setInterval` heartbeats, and dangling `AbortController` closures have caused multi-GB leaks in server mode when subscribers disconnect or errors go unhandled.
   - *Mitigation:* Use a single centralized subscriber forwarding to NATS JetStream rather than per-session SSE loops, and ensure `AbortController` + timers are cleaned up on every exit path.
5. **SQLite contention (if not swapped):**
   - Multiple OS processes sharing a single local `opencode.db` hit `SQLITE_BUSY` with zero busy timeout. Solved by replacing SQLite with the PG adapter (or isolating one DB per worker process).
6. **File collisions:**
   - Concurrent sessions sharing the same local directory overwrite each other's files. Solved by isolated sandboxes or git worktrees.
7. **Other practical limits:**
   - LLM provider RPM/TPM rate limits and API costs.
   - Runaway recursive agent loops (enforce hard step/timeout/token budgets).
   - CLI/TUI session listing caps (extract outputs to PG rather than relying on `session.list()`).

## 5. Pragmatic Rollout Plan

No need to hyper-optimize up front:
1. Build the thin wrapper/control plane with Postgres durability + NATS JetStream event stream.
2. Run OpenCode SDK + server plugins as-is inside bounded worker pools (keeping built-in coding heuristics, subagents, and tooling).
3. Add worker recycling on an RSS memory threshold as a simple safety net.
4. Run a quick load spike on one worker (25 → 50 → 100 concurrent mock sessions) to measure RSS per active session, GC reclamation after session cleanup, and event-loop lag for initial pool sizing.
5. Only optimize `Instance.state` / delta buffers if real traffic hits RAM ceilings earlier than desired.
