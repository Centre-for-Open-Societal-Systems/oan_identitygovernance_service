"""Keycloak admin client, called with the signed-in operator's token."""

from contextvars import ContextVar
from typing import Any

import httpx

from app.config import Settings
from app.envelope import RbacError

_config = Settings.get_config(strict=False)


# The token of the operator whose request is being served; set by `current_principal`.
_caller_token: ContextVar[str | None] = ContextVar("caller_token", default=None)


def use_caller_token(token: str) -> None:
    _caller_token.set(token)


def caller_token() -> str | None:
    return _caller_token.get()


class Keycloak:
    """Keycloak admin client. Every call is made with the signed-in operator's own token, so Keycloak enforces the
    operator's `realm-management` roles itself; this service has no admin identity of its own."""

    def __init__(self) -> None:
        self._http = httpx.AsyncClient(base_url=_config.keycloak_url, timeout=_config.http_timeout)

    async def request(
        self, method: str, path: str, expect: tuple[int, ...] = (200, 201, 204), **kw: Any
    ) -> httpx.Response:
        """Call `/admin/realms{path}`. A refusal by Keycloak is a 401/403; any other status outside `expect` becomes a 502."""
        token = _caller_token.get()
        if not token:
            raise RbacError("AUTH_REQUIRED", "Login required", 401)
        try:
            r = await self._http.request(
                method, f"/admin/realms{path}", headers={"Authorization": f"Bearer {token}"}, **kw
            )
        except httpx.HTTPError as e:
            raise RbacError("KEYCLOAK_UNREACHABLE", str(e), 502)
        if r.status_code in (401, 403) and r.status_code not in expect:
            raise RbacError(
                "KEYCLOAK_FORBIDDEN",
                f"Keycloak refused {method} {path}: the signed-in user lacks the realm-management role for it",
                r.status_code,
            )
        if r.status_code not in expect:
            raise RbacError("KEYCLOAK_ERROR", f"{method} {path} -> {r.status_code}: {r.text[:300]}", 502)
        return r

    async def find_client(self, realm: str, client_id: str) -> dict | None:
        r = await self.request("GET", f"/{realm}/clients", params={"clientId": client_id})
        return next(iter(r.json()), None)

    async def list_client_roles(self, realm: str, client_uuid: str) -> list[dict]:
        return (
            await self.request("GET", f"/{realm}/clients/{client_uuid}/roles", params={"max": 1000})
        ).json()

    async def create_client_role(
        self, realm: str, client_uuid: str, name: str, description: str | None = None
    ) -> None:
        payload: dict[str, Any] = {"name": name}
        if description is not None:
            payload["description"] = description
        await self.request("POST", f"/{realm}/clients/{client_uuid}/roles", expect=(201, 409), json=payload)

    async def client_role(self, realm: str, client_uuid: str, name: str) -> dict:
        """The client role `name`, created first if it does not exist."""
        await self.create_client_role(realm, client_uuid, name)
        return next(r for r in await self.list_client_roles(realm, client_uuid) if r["name"] == name)

    async def find_user_id(self, realm: str, username: str) -> str | None:
        r = await self.request("GET", f"/{realm}/users", params={"username": username, "exact": "true"})
        return next((u["id"] for u in r.json()), None)

    async def get_user(self, realm: str, user_id: str) -> dict:
        r = await self.request("GET", f"/{realm}/users/{user_id}", expect=(200, 404))
        if r.status_code == 404:
            raise RbacError("USER_NOT_FOUND", "User not found", 404)
        return r.json()

    async def add_client_roles(self, realm: str, user_id: str, client_uuid: str, roles: list[dict]) -> None:
        await self.request(
            "POST", f"/{realm}/users/{user_id}/role-mappings/clients/{client_uuid}", json=roles
        )


keycloak = Keycloak()
