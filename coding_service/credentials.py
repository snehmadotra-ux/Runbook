"""Credential stores: HashiCorp Vault (dedicated KV v2 mount) and local dev fallback."""

from __future__ import annotations

import threading
from typing import Protocol

import httpx

from .config import Settings


class CredentialStore(Protocol):
    def get_secret(self, user_id: str, provider: str) -> dict[str, str] | None: ...
    def put_secret(self, user_id: str, provider: str, data: dict[str, str]) -> None: ...
    def delete_secret(self, user_id: str, provider: str) -> None: ...


class VaultCredentialStore:
    """KV v2 HTTP client scoped strictly to `{mount}/data/users/{user_id}/{provider}`."""

    def __init__(self, vault_addr: str, mount: str, token: str, timeout: float = 10.0) -> None:
        if not token:
            raise ValueError("VAULT_TOKEN is required when CODING_CREDENTIAL_MODE=vault")
        self.vault_addr = vault_addr.rstrip("/")
        self.mount = mount.strip("/")
        self._headers = {"X-Vault-Token": token}
        self._timeout = timeout

    def _data_url(self, user_id: str, provider: str) -> str:
        return f"{self.vault_addr}/v1/{self.mount}/data/users/{user_id}/{provider}"

    def _metadata_url(self, user_id: str, provider: str) -> str:
        return f"{self.vault_addr}/v1/{self.mount}/metadata/users/{user_id}/{provider}"

    def get_secret(self, user_id: str, provider: str) -> dict[str, str] | None:
        resp = httpx.get(
            self._data_url(user_id, provider),
            headers=self._headers,
            timeout=self._timeout,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data", {}).get("data")
        return dict(data) if isinstance(data, dict) else None

    def put_secret(self, user_id: str, provider: str, data: dict[str, str]) -> None:
        resp = httpx.post(
            self._data_url(user_id, provider),
            headers=self._headers,
            json={"data": data},
            timeout=self._timeout,
        )
        resp.raise_for_status()

    def delete_secret(self, user_id: str, provider: str) -> None:
        resp = httpx.delete(
            self._metadata_url(user_id, provider),
            headers=self._headers,
            timeout=self._timeout,
        )
        if resp.status_code != 404:
            resp.raise_for_status()


class LocalMemoryCredentialStore:
    """Thread-safe in-memory credential store for local dev & tests only."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: dict[tuple[str, str], dict[str, str]] = {}

    def get_secret(self, user_id: str, provider: str) -> dict[str, str] | None:
        with self._lock:
            val = self._secrets.get((user_id, provider))
            return dict(val) if val is not None else None

    def put_secret(self, user_id: str, provider: str, data: dict[str, str]) -> None:
        with self._lock:
            self._secrets[(user_id, provider)] = dict(data)

    def delete_secret(self, user_id: str, provider: str) -> None:
        with self._lock:
            self._secrets.pop((user_id, provider), None)


def build_credential_store(settings: Settings) -> CredentialStore:
    if settings.credential_mode == "vault":
        return VaultCredentialStore(
            vault_addr=settings.vault_addr,
            mount=settings.vault_mount,
            token=settings.vault_token or "",
        )
    if settings.credential_mode == "local":
        return LocalMemoryCredentialStore()
    raise ValueError(f"Unsupported credential_mode: {settings.credential_mode!r}")
