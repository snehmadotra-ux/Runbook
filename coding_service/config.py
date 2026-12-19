"""Environment-driven configuration for the Coding Service."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    pg_dsn: str = "postgresql://postgres:postgres@127.0.0.1:5432/openhands_poc"
    pg_pool_min: int = 2
    pg_pool_max: int = 20

    # Identity (Keycloak dedicated realm)
    identity_mode: str = "keycloak"  # "keycloak" | "dev"
    keycloak_issuer_url: str = "http://127.0.0.1:8180/realms/coding-platform"
    keycloak_audience: str = "coding-service"

    # Credentials (HashiCorp Vault dedicated KV v2 mount)
    credential_mode: str = "vault"  # "vault" | "local"
    vault_addr: str = "http://127.0.0.1:8200"
    vault_mount: str = "coding-platform"
    vault_token: str | None = None

    # Sandboxes (strict 1:1 per user_id)
    sandbox_mode: str = "local"  # "local" | "opensandbox"
    opensandbox_domain: str = "127.0.0.1:8090"
    opensandbox_runtime: str = "python:3.11"

    # OpenHands worker pool
    worker_threads: int = 30
    llm_model: str = "openai/fake-coder"
    llm_base_url: str | None = None
    llm_default_api_key: str = "fake-key"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            pg_dsn=os.getenv("CODING_PG_DSN", cls.pg_dsn),
            pg_pool_min=int(os.getenv("CODING_PG_POOL_MIN", str(cls.pg_pool_min))),
            pg_pool_max=int(os.getenv("CODING_PG_POOL_SIZE", str(cls.pg_pool_max))),
            identity_mode=os.getenv("CODING_IDENTITY_MODE", cls.identity_mode),
            keycloak_issuer_url=os.getenv("KEYCLOAK_ISSUER_URL", cls.keycloak_issuer_url),
            keycloak_audience=os.getenv("KEYCLOAK_AUDIENCE", cls.keycloak_audience),
            credential_mode=os.getenv("CODING_CREDENTIAL_MODE", cls.credential_mode),
            vault_addr=os.getenv("VAULT_ADDR", cls.vault_addr),
            vault_mount=os.getenv("VAULT_MOUNT", cls.vault_mount),
            vault_token=os.getenv("VAULT_TOKEN"),
            sandbox_mode=os.getenv("CODING_SANDBOX_MODE", cls.sandbox_mode),
            opensandbox_domain=os.getenv("OPENSANDBOX_DOMAIN", cls.opensandbox_domain),
            opensandbox_runtime=os.getenv("OPENSANDBOX_RUNTIME", cls.opensandbox_runtime),
            worker_threads=int(os.getenv("CODING_WORKER_THREADS", str(cls.worker_threads))),
            llm_model=os.getenv("CODING_LLM_MODEL", cls.llm_model),
            llm_base_url=os.getenv("CODING_LLM_BASE_URL"),
            llm_default_api_key=os.getenv("CODING_LLM_API_KEY", cls.llm_default_api_key),
        )
