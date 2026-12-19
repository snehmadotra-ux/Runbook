# Coding Service — Plan, Structure & Directory Layout

```mermaid
flowchart TB
    Client["Client (Web / CLI / API)"] --> CS["Coding Service (Control Plane)"]

    subgraph CoreServices["7 Coordinated Independent Services"]
        KC["1. Keycloak (realm: coding-platform)"]
        VT["2. HashiCorp Vault (mount: coding-platform/)"]
        GW["3. AI Gateway (virtual keys / budgets)"]
        PG["4. PostgreSQL 19.0 (db: openhands_poc)"]
        NATS["7. NATS JetStream (events & turn queue)"]
        WP["6. OpenHands Worker Pool (bounded threads ~30/worker)"]
        SBX["5. Sandboxer (1 sandbox per user_id)"]
    end

    CS -->|"JWT verify (sub, org_id, roles)"| KC
    CS -->|"Scoped secret lookup"| VT
    CS -->|"Metadata, RBAC, audit"| PG
    CS -->|"Enqueue turns / stream events"| NATS
    NATS --> WP
    WP -->|"Durable state & EventLog (FileStore)"| PG
    WP -->|"OpenAI-compat API"| GW
    WP -->|"Remote tool RPC (write / run)"| SBX
    CS -->|"1:1 lifecycle (PRIMARY KEY user_id)"| SBX
```

Minimal, multi-tenant control plane that coordinates **7 independent services**, each isolated by its own namespace (zero overlap with other projects):

| # | Independent Service | Role | Isolated Boundary |
| :-: | :--- | :--- | :--- |
| 1 | **Keycloak** | Identity (authn + realm roles + `org_id`) | Dedicated realm: `coding-platform` |
| 2 | **HashiCorp Vault** | Credentials (user/org secrets) | Dedicated KV v2 mount: `coding-platform/` + scoped policy |
| 3 | **AI Gateway** *(LiteLLM / proxy)* | LLM routing, rate limits, spend caps, virtual keys | Dedicated virtual key / team budget (`coding-platform`) |
| 4 | **PostgreSQL 19.0** | Durability (metadata, sandbox map, OpenHands transcripts) | Dedicated database: `openhands_poc` |
| 5 | **Sandboxer** *(OpenSandbox / microVMs)* | Isolated code execution | **1 sandbox per `user_id`** (`user_sandboxes.user_id PRIMARY KEY`) |
| 6 | **OpenHands Worker Pool** | Stateless agent execution loops | Bounded thread pool (`~30` threads/worker) + RSS auto-recycle |
| 7 | **NATS JetStream** *(next)* | Streaming event fan-out & turn queue | Dedicated stream/subjects (`coding.sessions.<id>.events`) |

---

## RBAC & Tenancy Model (`org = team`)

Three roles mapped to explicit permission strings (`ROLE_PERMISSIONS` dict — code checks permissions, never raw role names):

| Role | Scope | Permissions |
| :--- | :--- | :--- |
| **`developer`** | Own `user_id` | `session:use`, `credential:self`, `sandbox:self`, `usage:self` |
| **`org_admin`** | Own `org_id` only | All `developer` permissions + `org:limits`, `org:usage`, `org:sandboxes` |
| **`platform_admin`** | Global (all orgs) | All `org_admin` permissions + `platform:limits`, `platform:usage`, `platform:sandboxes` |

- **Single-user signup:** Auto-assign `org_id = personal:<user_id>` so there is no special-case code path for solo users vs. teams.
- **Enforcement:** Never trust `user_id`, `org_id`, or roles from request bodies — always read them from the validated Keycloak JWT (`sub`, `org_id` claim mapper, `realm_access.roles`). Scope every DB query by `user_id` or `org_id` at the SQL layer.
- **Audit trail:** Log every `org_admin` / `platform_admin` write action (actor, target, old value → new value, timestamp).

---

## Directory Layout

```text
c:\Coding Platfrom\
├── coding-service-plan.md        # This plan & layout reference
├── devin-platform-notes.md       # Earlier research notes
├── coding_service\               # Production-structured service package
│   ├── __init__.py
│   ├── schema.sql                # Postgres schema (user_sandboxes, sessions)
│   ├── config.py                 # Env-driven Settings dataclass
│   ├── db.py                     # psycopg_pool wrapper + schema bootstrap
│   ├── identity.py               # IdentityProvider protocol (Keycloak OIDC + local dev)
│   ├── credentials.py            # CredentialStore protocol (Vault KV v2 + local dev)
│   ├── filestore.py              # PostgresFileStore (exact OpenHands FileStore contract)
│   ├── sandboxes.py              # SandboxManager (strict 1:1 user_id -> sandbox_id)
│   ├── tools.py                  # OpenHands sandbox_write / sandbox_run tools
│   ├── worker_pool.py            # Bounded ThreadPoolExecutor + LocalConversation runner
│   └── api.py                    # Starlette ASGI HTTP API (zero extra deps)
├── poc\                          # Existing standalone PoC & benchmarks (kept intact)
│   ├── fake_llm.py               # Reusable OpenAI-compatible Fake LLM server
│   ├── pg_filestore.py
│   ├── sandbox_backend.py
│   ├── sandbox_tools.py
│   ├── run_poc.py
│   ├── test_pg_durability.py
│   └── bench_concurrency.py
└── tests\
    └── test_coding_service.py    # End-to-end multi-user test against live Postgres + Fake LLM
```

---

## Module Contracts & Non-Negotiable Rules

1. **`identity.py` (`IdentityProvider`)**
   - `authenticate(authorization_header: str | None) -> AuthenticatedUser`
   - `KeycloakIdentityProvider` fetches JWKS from `{issuer}/protocol/openid-connect/certs`, validates RS256 signature, issuer, audience, and expiry, and maps `sub` → `user_id`.
   - `LocalDevIdentityProvider` accepts `Bearer dev:<user_id>` **only** when `CODING_IDENTITY_MODE=dev`.

2. **`credentials.py` (`CredentialStore`)**
   - `get_secret(user_id, provider) -> dict[str, str] | None`
   - `put_secret(user_id, provider, data) -> None`
   - `delete_secret(user_id, provider) -> None`
   - `VaultCredentialStore` calls Vault HTTP API KV v2 at `{vault_addr}/v1/{vault_mount}/data/users/{user_id}/{provider}` using `X-Vault-Token` (or AppRole token). Never logs secret values.
   - `LocalMemoryCredentialStore` is used **only** when `CODING_CREDENTIAL_MODE=local`.

3. **`sandboxes.py` (`SandboxManager`)**
   - **Rule:** One sandbox per `user_id` — enforced both by `PRIMARY KEY (user_id)` in Postgres and `SELECT ... FOR UPDATE` when creating.
   - Multiple sessions belonging to the same `user_id` reuse that user's sandbox.
   - Two different `user_id`s **always** get separate sandboxes.

4. **`filestore.py` (`PostgresFileStore`)**
   - Exact extension of `openhands.sdk.io.base.FileStore` (all 7 methods, `snake_case`).
   - Transaction-scoped `pg_advisory_xact_lock` + thread-local connection reuse inside `lock()` (prevents the pool self-deadlock we caught at 50 threads).

5. **`worker_pool.py` (`WorkerPool`)**
   - Bounded `ThreadPoolExecutor(max_workers=settings.worker_max_threads)` (default `30`).
   - Serializes turns per `session_id` via `PostgresFileStore.lock()`.
   - Injects only that `user_id`'s credentials for the duration of the turn.

6. **`api.py` (Starlette ASGI)**
   - `GET /health`
   - `GET /sandbox` → returns the authenticated user's sandbox record
   - `PUT /credentials/{provider}` / `DELETE /credentials/{provider}` → stores/removes user secret in Vault
   - `POST /sessions` / `GET /sessions` / `GET /sessions/{session_id}`
   - `POST /sessions/{session_id}/turns` → runs a turn through `WorkerPool` and returns updated session state

---

## Key Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `CODING_PG_DSN` | `postgresql://postgres@127.0.0.1:5432/openhands_poc` | Dedicated Postgres database |
| `CODING_PG_POOL_SIZE` | `20` | Max connections per worker process |
| `CODING_IDENTITY_MODE` | `keycloak` | `keycloak` or `dev` |
| `KEYCLOAK_ISSUER_URL` | `http://127.0.0.1:8180/realms/coding-platform` | Dedicated realm issuer |
| `KEYCLOAK_AUDIENCE` | `coding-service` | Expected JWT `aud` claim |
| `CODING_CREDENTIAL_MODE` | `vault` | `vault` or `local` |
| `VAULT_ADDR` | `http://127.0.0.1:8200` | Shared Vault server address |
| `VAULT_MOUNT` | `coding-platform` | Dedicated KV v2 mount name |
| `VAULT_TOKEN` | *(required in vault mode)* | Scoped policy token / AppRole token |
| `CODING_SANDBOX_MODE` | `local` | `local` or `opensandbox` |
| `OPENSANDBOX_DOMAIN` | `127.0.0.1:8090` | OpenSandbox server address |
| `CODING_WORKER_THREADS` | `30` | Bounded thread pool size per worker |
| `CODING_LLM_MODEL` | `openai/fake-coder` | Default model via LiteLLM |
| `CODING_LLM_BASE_URL` | *(optional)* | Custom OpenAI-compatible gateway URL |

---

## Verified Baseline (PoC & Live Postgres Tests)
- **OpenHands v1.73.1 + `LocalTempBackend` (Fake LLM):** `100/100` concurrent sessions passed; sweet spot `~25–50` threads/worker (`288.9 MB` import baseline, `~0.32–0.41 MB` active session delta).
- **OpenHands + `PostgresFileStore` (`pool=20`, PostgreSQL 19.0):** `50/50` passed (`4.58s` wall, `10.9 sess/s`, `332.4 MB` peak RSS) after adding thread-local connection reuse inside `lock()` to prevent pool self-deadlock.
- **`coding_service` multi-user test (`tests/test_coding_service.py`):** Passed — `401` auth guard, strict `1-sandbox-per-user`, `404` cross-user isolation, per-user credential resolution, and concurrent turns.

## Next Steps After Wiring
1. Wire `org_id`, `ROLE_PERMISSIONS`, and `/admin` endpoints (usage + limits + audit log) into `coding_service/`.
2. Point `CODING_IDENTITY_MODE=keycloak` + `CODING_CREDENTIAL_MODE=vault` + `CODING_LLM_BASE_URL` at your running Keycloak (`coding-platform` realm), Vault (`coding-platform/` KV v2 mount), and AI Gateway.
3. Add NATS JetStream event fan-out for live token streaming and cross-worker queue dispatch.
