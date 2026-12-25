"""Create a user in each service whose roles they gain or lose, so they exist there before their first sign-in.

Best effort: it runs after the role change, in the background, and never fails or undoes it. Failures are logged.
The service endpoint is idempotent, so the next role change retries it.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import quote

from app.adapters.service import ServiceAdapter
from app.envelope import RbacError
from app.keycloak import caller_token, keycloak
from app.services.common import app_kind, managed_clients

_logger = logging.getLogger(__name__)
_PAGE = 200
_tasks: set[asyncio.Task] = set()
_limit = asyncio.Semaphore(5)

# The users affected by a change and the application clients of the roles that changed.
Targets = tuple[list[str], list[dict]]


def provision_later(realm: str, targets: Callable[[], Awaitable[Targets]]) -> None:
    """Never raises and never delays the request. The task keeps the operator's token of this request."""
    task = asyncio.get_running_loop().create_task(_provision(realm, targets))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _provision(realm: str, targets: Callable[[], Awaitable[Targets]]) -> None:
    async with _limit:
        try:
            user_ids, clients = await targets()
        except Exception:
            _logger.exception(
                "User provisioning in realm %s failed: cannot read the affected users or applications", realm
            )
            return
        for client in clients:
            try:
                await _provision_service(realm, client, user_ids)
            except Exception:
                _logger.exception("User provisioning in %s/%s failed", realm, client.get("clientId"))


async def _provision_service(realm: str, client: dict, user_ids: list[str]) -> None:
    client_id = client["clientId"]
    # Registries are not oan_auth_service sites.
    if app_kind(realm, client_id) == "registry":
        return
    async with ServiceAdapter(client, caller_token()) as svc:
        for user_id in user_ids:
            try:
                user = await keycloak.get_user(realm, user_id)
                # `composite` is the effective roles, including those inherited from groups.
                path = f"/{realm}/users/{user_id}/role-mappings/clients/{client['id']}/composite"
                roles = sorted(r["name"] for r in (await keycloak.request("GET", path)).json())
                await svc.ensure_user(realm, client_id, user, roles)
            except RbacError as e:
                _logger.error(
                    "User %s was not provisioned in %s/%s: %s %s",
                    user_id,
                    realm,
                    client_id,
                    e.code,
                    e.message,
                )
                # The service is down, has no such endpoint or no login option: the other users would fail the same way.
                if e.code == "SERVICE_UNREACHABLE" or "-> 404" in e.message:
                    return


async def group_lineage(realm: str, group: dict) -> list[dict]:
    """The group and its parents: a member holds the roles of all of them."""
    names = group["path"].strip("/").split("/")
    out = [group]
    for depth in range(1, len(names)):
        path = quote("/".join(names[:depth]))
        out.append((await keycloak.request("GET", f"/{realm}/group-by-path/{path}")).json())
    return out


async def group_tree(realm: str, group_id: str) -> list[dict]:
    """The group and all its subgroups, whose members inherit its roles."""
    group = (await keycloak.request("GET", f"/{realm}/groups/{group_id}")).json()
    children = group.get("subGroups") or []
    # Newer Keycloak versions only report the count and list the children separately.
    if not children and group.get("subGroupCount"):
        children = await _pages(f"/{realm}/groups/{group_id}/children")
    out = [group]
    for child in children:
        out += await group_tree(realm, child["id"])
    return out


async def member_ids(realm: str, groups: list[dict]) -> list[str]:
    ids: dict[str, None] = {}
    for group in groups:
        ids.update({u["id"]: None for u in await _pages(f"/{realm}/groups/{group['id']}/members")})
    return list(ids)


async def role_clients(realm: str, groups: list[dict]) -> list[dict]:
    """The managed applications in which any of `groups` holds a role."""
    out = []
    for client in await managed_clients(realm):
        for group in groups:
            path = f"/{realm}/groups/{group['id']}/role-mappings/clients/{client['id']}"
            if (await keycloak.request("GET", path)).json():
                out.append(client)
                break
    return out


async def _pages(path: str) -> list[dict]:
    out: list[dict] = []
    while True:
        rows = (await keycloak.request("GET", path, params={"first": len(out), "max": _PAGE})).json()
        out += rows
        if len(rows) < _PAGE:
            return out
