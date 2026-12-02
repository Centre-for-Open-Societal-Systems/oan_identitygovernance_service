"""Calls to a managed service's admin API. The service writes its own role to Keycloak as well."""
import httpx

from app.config import Settings
from app.envelope import RbacError

_config = Settings.get_config(strict=False)
_RIGHTS = ("select", "read", "write", "create", "delete", "submit", "cancel", "amend", "print", "email", "report", "import", "export", "share")


def _service_admin_url(url: str) -> str:
    base = url.rstrip("/")
    return base if base.endswith("/v1/admin") else f"{base}/v1/admin"


class ServiceAdapter:
    """The admin API of `oan_auth_service` (/v1/admin on any oan_* site). Roles are Frappe roles named with the
    service prefix; a permission is a (doctype, right) pair, e.g. ("Farmer", "read"). Responses carry the payload in `data`.

    POST  /roles {role}                                  create
    PUT   /credentials {realm, client_id, client_secret}  set the service's Keycloak admin client; needs write on OAN IAM Service
    DELETE /permissions {role, doctype, permlevel}       remove one rule; a role with rules cannot be deleted
    DELETE /roles/{role}                                 delete
    GET  /permissions?role=&doctype=                    rows (one per role, level) with a 0/1 per right
    PUT   /permissions {role, doctype, permlevel, permissions: {right: bool}}

    Called with the operator's own token: the service sees the operator, and its doctype permissions decide.
    Use as `async with ServiceAdapter(client, p.token) as svc:`.
    """

    def __init__(self, client: dict, token: str) -> None:
        """`client` is the application's Keycloak client; its root URL is the admin API."""
        if not client.get("rootUrl"):
            raise RbacError("NO_ADMIN_API", f"Application {client['clientId']} has no admin API URL (root URL)", 409)
        headers = {"Authorization": f"Bearer {token}"}
        self._http = httpx.AsyncClient(base_url=_service_admin_url(client["rootUrl"]), headers=headers, timeout=_config.http_timeout)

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

    async def set_credentials(self, realm: str, client_id: str, client_secret: str) -> None:
        """Hand the application's own Keycloak client to the service as its admin client, so it can mirror roles into Keycloak."""
        await self.request("PUT", "/credentials", json={"realm": realm, "client_id": client_id, "client_secret": client_secret})

    async def create_role(self, name: str) -> None:
        await self.request("POST", "/roles", json={"role": name})

    async def delete_role(self, name: str) -> None:
        """The service refuses to delete a role its permission rules still link to, so remove the rules first."""
        rows = (await self.request("GET", "/permissions", params={"role": name})).get("data") or []
        for r in rows:
            if not r.get("if_owner"):
                await self.request("DELETE", "/permissions", params={"role": name, "doctype": r["doctype"], "permlevel": r.get("permlevel") or 0})
        await self.request("DELETE", f"/roles/{name}")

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
        current = {(p["resource"], p.get("permlevel") or 0, p["action"]) for p in await self.get_permissions(name)}
        for doctype, level in sorted({(d, l) for d, l, _ in wanted | current}):
            rights = {a: (doctype, level, a) in wanted for a in _RIGHTS if (doctype, level, a) in wanted | current}
            await self.request("PUT", "/permissions", json={"role": name, "doctype": doctype, "permlevel": level, "permissions": rights})
