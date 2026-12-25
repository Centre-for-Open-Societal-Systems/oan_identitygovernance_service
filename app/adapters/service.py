"""Calls to a managed service's admin API. The service writes its own role to Keycloak as well."""

from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.envelope import RbacError

_config = Settings.get_config(strict=False)
_RIGHTS = (
    "select",
    "read",
    "write",
    "create",
    "delete",
    "submit",
    "cancel",
    "amend",
    "print",
    "email",
    "report",
    "import",
    "export",
    "share",
)


def _service_admin_url(url: str) -> str:
    base = url.rstrip("/")
    return base if base.endswith("/v1/admin") else f"{base}/v1/admin"


_DISCOVERY_MAX_BYTES = 64 * 1024


async def discover_application(admin_api_url: str, realm: str) -> str:
    """The Keycloak client of a service in `realm`, read from its public login options (`GET /v1/auth/iam/providers`).
    The option whose key is the realm name carries it as `application`; with no such key, the only option that names
    an application is used, and several of them are ambiguous. Only that fixed path is requested, with no
    redirects, a timeout and a size cap, since the URL comes from the operator."""
    admin = _service_admin_url(admin_api_url)
    parsed = urlparse(admin)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
    ):
        raise RbacError("BAD_ADMIN_API_URL", "The admin API URL must be https", 400)
    url = f"{admin[: -len('/v1/admin')]}/v1/auth/iam/providers"
    try:
        async with httpx.AsyncClient(timeout=_config.http_timeout, follow_redirects=False) as c:
            r = await c.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise RbacError("SERVICE_UNREACHABLE", str(e), 502)
    if r.status_code != 200 or len(r.content) > _DISCOVERY_MAX_BYTES:
        raise RbacError(
            "SERVICE_ERROR", f"GET {parsed.path or ''}/auth/iam/providers answered {r.status_code}", 502
        )
    try:
        providers = r.json()["data"]["providers"]
    except (ValueError, KeyError, TypeError):
        raise RbacError("SERVICE_ERROR", "The service's login options are not in the expected shape", 502)
    if not any("application" in p for p in providers):
        raise RbacError(
            "DISCOVERY_UNSUPPORTED", "This service does not report its client; give client_id", 409
        )
    row = next((p for p in providers if p.get("key") == realm), None)
    if not row:
        # The key is only a label, so a service with a single client-bound option is not rejected for naming it otherwise.
        bound = [p for p in providers if p.get("application")]
        if len(bound) != 1:
            raise RbacError(
                "NO_REALM_LOGIN_OPTION",
                f"The service has no login option keyed '{realm}' and {len(bound)} others name an application; give client_id",
                404 if not bound else 409,
            )
        row = bound[0]
    if not row.get("application"):
        raise RbacError("NO_APPLICATION", f"The '{realm}' login option has no application set", 409)
    return row["application"]


class ServiceAdapter:
    # The rights the service stores for a role on a resource; the console offers exactly these.
    rights: tuple[str, ...] | None = _RIGHTS
    """The admin API of `oan_auth_service` (/v1/admin on any oan_* site). Roles are Frappe roles named with the
    service prefix; a permission is a (doctype, right) pair, e.g. ("Farmer", "read"). Responses carry the payload in `data`.

    POST  /roles {role}                                  create
    DELETE /permissions {role, doctype, permlevel}       remove one rule; a role with rules cannot be deleted
    DELETE /roles/{role}                                 delete
    POST  /delegated-users {realm, client_id, sub, ...}  ensure the user's account exists
    GET  /permissions?role=&doctype=                    rows (one per role, level) with a 0/1 per right
    PUT   /permissions {role, doctype, permlevel, permissions: {right: bool}}

    Called with the operator's own token: the service sees the operator, and its doctype permissions decide.
    Use as `async with ServiceAdapter(client, p.token) as svc:`.
    """

    def __init__(self, client: dict, token: str) -> None:
        """`client` is the application's Keycloak client; its root URL is the admin API."""
        if not client.get("rootUrl"):
            raise RbacError(
                "NO_ADMIN_API", f"Application {client['clientId']} has no admin API URL (root URL)", 409
            )
        headers = {"Authorization": f"Bearer {token}"}
        self._http = httpx.AsyncClient(
            base_url=_service_admin_url(client["rootUrl"]), headers=headers, timeout=_config.http_timeout
        )

    async def __aenter__(self) -> "ServiceAdapter":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    async def request(self, method: str, path: str, **kw) -> dict:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise RbacError("SERVICE_UNREACHABLE", str(e), 502)
        if r.status_code >= 400:
            raise RbacError("SERVICE_ERROR", f"{method} {path} -> {r.status_code}: {r.text[:300]}", 502)
        return r.json() if r.content else {}

    async def ensure_user(self, realm: str, client_id: str, user: dict, roles: list[str]) -> None:
        """Create the account of the Keycloak user `user` unless the service already has it."""
        body = {
            "realm": realm,
            "client_id": client_id,
            "sub": user["id"],
            "username": user.get("username"),
            "email": user.get("email"),
            "first_name": user.get("firstName"),
            "last_name": user.get("lastName"),
            "roles": roles,
        }
        await self.request("POST", "/delegated-users", json=body)

    async def create_role(self, name: str) -> bool:
        """True when the service created the role, False when it already had it (409 DUPLICATE_ENTRY)."""
        try:
            await self.request("POST", "/roles", json={"role": name})
        except RbacError as e:
            if e.code != "SERVICE_ERROR" or "-> 409" not in e.message or "already exists" not in e.message:
                raise
            return False
        return True

    async def delete_role(self, name: str) -> None:
        """The service deletes the role with its permission rules and its Keycloak client role in one request."""
        await self.request("DELETE", f"/roles/{name}")

    async def has_role(self, name: str) -> bool:
        """Whether the service knows the role (`GET /roles` lists its roles, including those on its Keycloak client)."""
        rows = (await self.request("GET", "/roles")).get("data") or []
        return any(r.get("name") == name for r in rows)

    async def list_catalogue(self) -> None:
        """A service grants fixed rights on any doctype, so there is no list of permissions to offer."""
        return None

    async def get_permissions(self, name: str, doctype: str | None = None) -> list[dict]:
        """Unconditional rules of the role, one pair per granted right and permission level; `doctype` filters in the service."""
        params = {"role": name, **({"doctype": doctype} if doctype else {})}
        rows = (await self.request("GET", "/permissions", params=params)).get("data") or []
        return [
            {"resource": r["doctype"], "action": right, "permlevel": r.get("permlevel") or 0}
            for r in rows
            if r.get("active", True) and not r.get("if_owner")
            for right in _RIGHTS
            if r.get(right)
        ]

    async def set_permissions(self, name: str, pairs: list[dict]) -> None:
        """Grant `pairs` and revoke every other right the role holds on those (doctype, level) rules or on any it holds today."""
        wanted = {(p["resource"], p.get("permlevel") or 0, p["action"]) for p in pairs}
        current = {
            (p["resource"], p.get("permlevel") or 0, p["action"]) for p in await self.get_permissions(name)
        }
        for doctype, level in sorted({(d, l) for d, l, _ in wanted | current}):
            rights = {
                a: (doctype, level, a) in wanted for a in _RIGHTS if (doctype, level, a) in wanted | current
            }
            await self.request(
                "PUT",
                "/permissions",
                json={"role": name, "doctype": doctype, "permlevel": level, "permissions": rights},
            )
