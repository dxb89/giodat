"""Authentication: turn request headers into a verified User.

Modes (AUTH_MODE):
  jwt          production. `Authorization: Bearer <token>`; signature, expiry,
               issuer and audience are verified. Keys come from a JWKS URL
               (RS256/ES256 from your IdP) or a shared secret (HS256, dev/tests).
  dev-headers  local only. Trusts X-User-Id / X-Tenant-Id. Never enable in prod.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Mapping, Optional

from .config import Settings
from .domain import User

log = logging.getLogger(__name__)
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Unauthorized(Exception):
    """No valid credentials (not a business rule: authentication)."""
    code = "unauthorized"


class DevHeaderAuthenticator:
    def authenticate(self, headers: Mapping[str, str]) -> User:
        user_id = headers.get("x-user-id", "")
        tenant_id = headers.get("x-tenant-id", "")
        if not (_ID.fullmatch(user_id) and _ID.fullmatch(tenant_id)):
            raise Unauthorized("missing or invalid credentials")
        roles = tuple(r.strip() for r in headers.get("x-user-roles", "").split(",") if r.strip())
        return User(user_id=user_id, tenant_id=tenant_id, roles=roles)


class JwtAuthenticator:
    def __init__(self, settings: Settings,
                 key_resolver: Optional[Callable[[str], object]] = None):
        import jwt

        self._jwt = jwt
        self.s = settings
        self.algorithms = [a.strip() for a in settings.jwt_algorithms.split(",") if a.strip()]
        if not self.algorithms or "none" in (a.lower() for a in self.algorithms):
            raise ValueError("JWT_ALGORITHMS must list real algorithms")
        self._key: Callable[[str], Any]  # token -> verification key (secret or public key)
        if key_resolver is not None:
            self._key = key_resolver
        elif settings.jwt_jwks_url:
            # caches keys and refetches on unknown `kid` (key rotation)
            client = jwt.PyJWKClient(settings.jwt_jwks_url, cache_keys=True, lifespan=300)
            self._key = lambda token: client.get_signing_key_from_jwt(token).key
        elif settings.jwt_secret:
            self._key = lambda token: settings.jwt_secret
        else:
            raise ValueError("AUTH_MODE=jwt needs JWT_JWKS_URL or JWT_SECRET")

    def authenticate(self, headers: Mapping[str, str]) -> User:
        auth = headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise Unauthorized("missing bearer token")
        jwt = self._jwt
        try:
            claims = jwt.decode(
                token,
                key=self._key(token),
                algorithms=self.algorithms,  # pinned: blocks alg confusion / "none"
                audience=self.s.jwt_audience or None,
                issuer=self.s.jwt_issuer or None,
                leeway=self.s.jwt_leeway_s,
                options={"require": ["exp", "sub"] + (["iss"] if self.s.jwt_issuer else [])
                         + (["aud"] if self.s.jwt_audience else [])},
            )
        except jwt.ExpiredSignatureError:
            raise Unauthorized("token expired") from None
        except (jwt.PyJWTError, ValueError) as exc:
            log.info("rejected token: %s", exc)
            raise Unauthorized("invalid token") from None
        sub = str(claims.get("sub", ""))
        user_id = self.s.jwt_subject_prefix + sub if sub else ""
        tenant_id = str(claims.get(self.s.jwt_tenant_claim, ""))
        if not (_ID.fullmatch(user_id) and _ID.fullmatch(tenant_id)):
            raise Unauthorized("token lacks a valid subject or tenant")
        verified = claims.get("email_verified")
        verified = verified is True or verified == "true"  # some IdPs (Cognito) send a string
        trusted = verified or (not self.s.jwt_require_email_verified and claims.get("email_verified") is None)
        email = claims.get("email") if trusted else None
        raw_roles = claims.get("roles", [])
        roles = tuple(str(r) for r in (raw_roles if isinstance(raw_roles, list) else str(raw_roles).split()))
        return User(user_id=user_id, tenant_id=tenant_id, email=str(email) if email else None,
                    name=str(claims.get("name", ""))[:200], roles=roles[:20])


def build_authenticator(settings: Settings) -> DevHeaderAuthenticator | JwtAuthenticator:
    if settings.auth_mode == "dev-headers":
        log.warning("AUTH_MODE=dev-headers: identity headers are trusted. Local development only!")
        return DevHeaderAuthenticator()
    if settings.auth_mode == "jwt":
        return JwtAuthenticator(settings)
    raise ValueError(f"unknown AUTH_MODE {settings.auth_mode!r}")
