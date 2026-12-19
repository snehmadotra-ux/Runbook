"""Identity & 3-role RBAC: developer, org_admin, platform_admin (org = team)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import jwt
from jwt import PyJWKClient

from .config import Settings

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "developer": frozenset({
        "session:use",
        "credential:self",
        "sandbox:self",
        "usage:self",
    }),
    "org_admin": frozenset({
        "session:use",
        "credential:self",
        "sandbox:self",
        "usage:self",
        "org:limits",
        "org:usage",
        "org:sandboxes",
    }),
    "platform_admin": frozenset({
        "session:use",
        "credential:self",
        "sandbox:self",
        "usage:self",
        "org:limits",
        "org:usage",
        "org:sandboxes",
        "platform:limits",
        "platform:usage",
        "platform:sandboxes",
    }),
}


class AuthenticationError(Exception):
    """Raised when a bearer token is missing or fails validation."""


class AuthorizationError(Exception):
    """Raised when an authenticated user lacks a required permission."""


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    org_id: str
    email: str | None = None
    roles: tuple[str, ...] = ("developer",)

    @property
    def permissions(self) -> frozenset[str]:
        perms: set[str] = set()
        for role in self.roles:
            perms.update(ROLE_PERMISSIONS.get(role, frozenset()))
        return frozenset(perms)

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def require(self, permission: str) -> None:
        if not self.has_permission(permission):
            raise AuthorizationError(f"Missing permission: {permission}")


class IdentityProvider(Protocol):
    def authenticate(self, authorization_header: str | None) -> AuthenticatedUser: ...


def _extract_bearer(authorization_header: str | None) -> str:
    if not authorization_header:
        raise AuthenticationError("Missing Authorization header")
    parts = authorization_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthenticationError("Expected 'Bearer <token>' header")
    return parts[1].strip()


class KeycloakIdentityProvider:
    """Validates RS256 JWTs issued by a dedicated Keycloak realm (e.g. coding-platform)."""

    def __init__(self, issuer_url: str, audience: str) -> None:
        self.issuer_url = issuer_url.rstrip("/")
        self.audience = audience
        jwks_url = f"{self.issuer_url}/protocol/openid-connect/certs"
        self._jwk_client = PyJWKClient(jwks_url)

    def authenticate(self, authorization_header: str | None) -> AuthenticatedUser:
        token = _extract_bearer(authorization_header)
        try:
            signing_key = self._jwk_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                issuer=self.issuer_url,
                audience=self.audience,
            )
        except Exception as exc:  # noqa: BLE001
            raise AuthenticationError(f"Invalid Keycloak token: {exc}") from exc

        sub = claims.get("sub")
        if not sub:
            raise AuthenticationError("JWT missing 'sub' claim")
        user_id = str(sub)
        org_id = str(claims.get("org_id") or f"personal:{user_id}")
        raw_roles = claims.get("realm_access", {}).get("roles", ())
        roles = tuple(r for r in raw_roles if r in ROLE_PERMISSIONS) or ("developer",)
        return AuthenticatedUser(
            user_id=user_id,
            org_id=org_id,
            email=claims.get("email"),
            roles=roles,
        )


class LocalDevIdentityProvider:
    """Dev-only provider accepting:
      - `Bearer dev:<user_id>` (personal org, developer role)
      - `Bearer dev:<user_id>:<org_id>:<role1,role2>`
    """

    def authenticate(self, authorization_header: str | None) -> AuthenticatedUser:
        token = _extract_bearer(authorization_header)
        if not token.startswith("dev:") or len(token) <= 4:
            raise AuthenticationError("Dev mode expects 'Bearer dev:<user_id>[:<org_id>:<roles>]'")
        parts = token[4:].split(":")
        user_id = parts[0].strip()
        if not user_id:
            raise AuthenticationError("Empty user_id in dev token")
        org_id = parts[1].strip() if len(parts) > 1 and parts[1].strip() else f"personal:{user_id}"
        if len(parts) > 2 and parts[2].strip():
            roles = tuple(r.strip() for r in parts[2].split(",") if r.strip() in ROLE_PERMISSIONS)
            if not roles:
                raise AuthenticationError(f"No valid roles in dev token: {parts[2]!r}")
        else:
            roles = ("developer",)
        return AuthenticatedUser(user_id=user_id, org_id=org_id, roles=roles)


def build_identity_provider(settings: Settings) -> IdentityProvider:
    if settings.identity_mode == "keycloak":
        return KeycloakIdentityProvider(
            issuer_url=settings.keycloak_issuer_url,
            audience=settings.keycloak_audience,
        )
    if settings.identity_mode == "dev":
        return LocalDevIdentityProvider()
    raise ValueError(f"Unsupported identity_mode: {settings.identity_mode!r}")
