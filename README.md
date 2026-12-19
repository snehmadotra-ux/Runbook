# Coding Platform

Devin-like multi-tenant coding platform coordinating **OpenHands SDK v1.73.1**, **per-user sandboxes**, **Keycloak**, **HashiCorp Vault**, **LiteLLM**, **PostgreSQL**, and **NATS JetStream**.

See [coding-service-plan.md](./coding-service-plan.md) for the full architecture diagram, RBAC model (`developer` / `org_admin` / `platform_admin`), and namespace isolation map.

## Layout

```text
coding_service/   # Standalone control plane + OpenHands /api/* passthrough routes
frontend/         # MIT-licensed OpenHands Agent Canvas (v1.73.1 lockstep, prod Dockerfile)
infra/            # Docker Compose stack for all 8 services + LiteLLM & WSL setup
poc/              # Fake LLM server, PostgresFileStore PoC, and concurrency benchmarks
tests/            # Multi-org RBAC & OpenHands passthrough end-to-end verification
```

## Quick Start (Linux / WSL2 with 8+ GB RAM recommended)

```bash
cp infra/.env.example infra/.env
# Add GEMINI_API_KEY and LITELLM_MASTER_KEY to infra/.env

cd infra
docker compose up -d --build
docker compose ps
```

### Ports
- **Frontend (prod nginx):** `http://127.0.0.1:3001`
- **Coding Service API:** `http://127.0.0.1:8000` (`/health`, `/server_info`, `/api/*`)
- **PostgreSQL:** `127.0.0.1:5432` (DB: `openhands_poc`)
- **HashiCorp Vault:** `http://127.0.0.1:8200` (mount: `coding-platform/`)
- **Keycloak:** `http://127.0.0.1:8180` (realm: `coding-platform`)
- **LiteLLM Gateway:** `http://127.0.0.1:4000`
- **OpenSandbox Server:** `http://127.0.0.1:8090`
- **NATS JetStream:** `4222` (client) / `8222` (monitor)

## Verified Baseline
- **OpenHands v1.73.1 + `LocalTempBackend`:** `100/100` concurrent sessions passed (`288.9 MB` import baseline, `~0.32–0.41 MB/sess`).
- **OpenHands + `PostgresFileStore` (`pool=20`):** `50/50` concurrent sessions passed (`4.58s`, `10.9 sess/s`, `332.4 MB` peak RSS) with thread-local connection reuse inside `lock()`.
- **Multi-org RBAC + OpenHands `/api/*` passthrough (`tests/test_coding_service.py`):** All checks green (`401`, `/me`, `1-sandbox-per-user`, `403`, `429` quotas, `admin_audit_log`, `/api/v1/*`).
