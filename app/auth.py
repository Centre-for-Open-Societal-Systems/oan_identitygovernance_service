"""Who is calling. Accepted credentials, in order:

1. `Authorization: Bearer <token>` (API clients, scripts)
2. `rbac_access` cookie set by this service after the direct login (routers/auth.py)
3. the staff IAM access-token cookie, when IAM_ISSUER is configured

All are Keycloak RS256 tokens. Rights are the caller's `realm-management` client roles.
"""

from dataclasses import dataclass, field

import jwt
from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool

from app.config import Settings
from app.envelope import RbacError
from app.keycloak import use_caller_token

_config = Settings.get_config(strict=False)

ACCESS_COOKIE = "rbac_access"
REFRESH_COOKIE = "rbac_refresh"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "central-rbac"

# What an operator may do is what Keycloak lets them do: their own `realm-management` client roles. A `manage-*` role
# also allows viewing, as in Keycloak. Keycloak enforces the same roles again on every admin call made with their token.
REALM_MANAGEMENT = "realm-management"
READ_CLIENTS = ("view-clients", "manage-clients")
WRITE_CLIENTS = ("manage-clients",)
READ_USERS = ("view-users", "manage-users")
WRITE_USERS = ("manage-users",)
ANY_ADMIN_ROLE = frozenset(READ_CLIENTS + READ_USERS)


DIRECT_ISSUER = f"{_config.keycloak_url}/realms/{_config.auth_realm}"

# issuer -> (jwks client, accepted azp values). The direct login and the staff IAM login can share one issuer (the
# staff realm) with different clients, so each issuer holds a set.
_trusted: dict[str, tuple[jwt.PyJWKClient, set[str]]] = {}


def _trust(issuer: str, azp: str) -> None:
    if not azp:
        return
    if issuer in _trusted:
        _trusted[issuer][1].add(azp)
    else:
        _trusted[issuer] = (jwt.PyJWKClient(f"{issuer.rstrip('/')}/protocol/openid-connect/certs"), {azp})


_trust(DIRECT_ISSUER, _config.auth_client_id)
if _config.iam_issuer:
    _trust(_config.iam_issuer, _config.iam_client_id)


@dataclass
class Principal:
    sub: str
    username: str
    roles: set[str] = field(default_factory=set)
    email: str | None = None
    name: str | None = None
    source: str = "bearer"
    token: str = ""


def decode(token: str) -> dict:
    try:
        iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError as e:
        raise RbacError("AUTH_INVALID", f"Invalid token: {e}", 401)
    if iss not in _trusted:
        raise RbacError("AUTH_INVALID", "Untrusted issuer", 401)
    jwks, azps = _trusted[iss]
    try:
        key = jwks.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=iss, options={"verify_aud": False})
    except jwt.ExpiredSignatureError:
        raise RbacError("AUTH_EXPIRED", "Token expired; refresh or log in again", 401)
    except jwt.PyJWTError as e:
        raise RbacError("AUTH_INVALID", f"Invalid token: {e}", 401)
    # IAM skips `aud`, so isolation between clients and realms rests on exact issuer + azp.
    if claims.get("azp") not in azps:
        raise RbacError("AUTH_INVALID", "Token was not issued for this client", 401)
    return claims


async def current_principal(request: Request) -> Principal:
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and bearer:
        token, source = bearer, "bearer"
    elif tok := request.cookies.get(ACCESS_COOKIE):
        token, source = tok, "cookie"
    elif _config.iam_issuer and (tok := request.cookies.get(_config.iam_cookie_name)):
        token, source = tok, "iam_cookie"
    else:
        raise RbacError("AUTH_REQUIRED", "Login required", 401)
    if source != "bearer" and request.method not in ("GET", "HEAD", "OPTIONS"):
        # Cookies are sent by the browser on its own, so writes need proof the call came from our frontend.
        if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            raise RbacError("CSRF", f"Missing {CSRF_HEADER}: {CSRF_VALUE} header", 403)
        origin = request.headers.get("origin")
        if origin and origin not in _config.cors_allow_origins:
            raise RbacError("CSRF", "Origin not allowed", 403)
    claims = await run_in_threadpool(decode, token)
    roles = set(claims.get("resource_access", {}).get(REALM_MANAGEMENT, {}).get("roles", []))
    use_caller_token(token)
    return Principal(
        sub=claims["sub"],
        username=claims.get("preferred_username", claims["sub"]),
        roles=roles,
        email=claims.get("email"),
        name=claims.get("name"),
        source=source,
        token=token,
    )


def require(*allowed: str):
    """Dependency: caller must hold one of the `realm-management` roles in `allowed`."""

    async def dep(p: Principal = Depends(current_principal)) -> Principal:
        if not p.roles.intersection(allowed):
            raise RbacError("FORBIDDEN", "Missing role for this action", 403)
        return p

    return dep
