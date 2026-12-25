"""Keycloak groups: a group holds the client roles of onboarded applications, and its members inherit them.
Nothing about a group is stored here."""

import logging

from app.envelope import RbacError
from app.keycloak import keycloak
from app.schemas import GroupOut
from app.services.common import audit, check_realm, managed_clients
from app.services.provisioning import (
    group_lineage,
    group_tree,
    member_ids,
    provision_later,
    role_clients,
)
from app.services.users import _kc_role_reps, _resolve_roles

_logger = logging.getLogger(__name__)


async def get_group(realm: str, group_id: str) -> dict:
    r = await keycloak.request("GET", f"/{check_realm(realm)}/groups/{group_id}", expect=(200, 404))
    if r.status_code == 404:
        raise RbacError("GROUP_NOT_FOUND", "Group not found", 404)
    return r.json()


async def create_group(actor: str, realm: str, name: str, parent_id: str | None) -> GroupOut:
    check_realm(realm)
    if parent_id:
        await get_group(realm, parent_id)
    path = f"/{realm}/groups/{parent_id}/children" if parent_id else f"/{realm}/groups"
    r = await keycloak.request("POST", path, expect=(201, 409), json={"name": name})
    if r.status_code == 409:
        raise RbacError("GROUP_EXISTS", f"A group named '{name}' already exists here", 409)
    group = await get_group(realm, r.headers["Location"].rsplit("/", 1)[1])
    audit(
        actor,
        "group.create",
        f"{realm}/{group.get('path') or name}",
        after={"id": group["id"], "parent_id": parent_id},
    )
    return GroupOut.of(group)


async def update_group(actor: str, realm: str, group_id: str, name: str) -> GroupOut:
    before = await get_group(realm, group_id)
    r = await keycloak.request(
        "PUT", f"/{realm}/groups/{group_id}", expect=(204, 409), json={**before, "name": name}
    )
    if r.status_code == 409:
        raise RbacError("GROUP_EXISTS", f"A group named '{name}' already exists here", 409)
    audit(
        actor,
        "group.update",
        f"{realm}/{before.get('path')}",
        before={"name": before["name"]},
        after={"name": name},
    )
    return GroupOut.of(await get_group(realm, group_id))


async def delete_group(actor: str, realm: str, group_id: str) -> dict:
    before = await get_group(realm, group_id)
    # Members and roles cannot be read once the group is gone.
    lost = None
    try:
        tree = await group_tree(realm, group_id)
        lost = (
            await member_ids(realm, tree),
            await role_clients(realm, tree + (await group_lineage(realm, before))[1:]),
        )
    except Exception:
        _logger.exception(
            "Members of group %s/%s will not be provisioned: cannot read them", realm, before.get("path")
        )
    await keycloak.request("DELETE", f"/{realm}/groups/{group_id}", expect=(204, 404))
    if lost:

        async def targets():
            return lost

        provision_later(realm, targets)
    audit(actor, "group.delete", f"{realm}/{before.get('path')}", before={"id": group_id})
    return {"id": group_id, "name": before["name"], "deleted": True}


async def group_roles(realm: str, group_id: str) -> list[dict]:
    """Client roles the group holds in each onboarded application."""
    await get_group(realm, group_id)
    out = []
    for client in await managed_clients(realm):
        held = (
            await keycloak.request("GET", f"/{realm}/groups/{group_id}/role-mappings/clients/{client['id']}")
        ).json()
        if held:
            out.append({"client_id": client["clientId"], "roles": sorted(r["name"] for r in held)})
    return out


async def assign_role(actor: str, realm: str, group_id: str, ref: dict, grant: bool) -> list[dict]:
    group = await get_group(realm, group_id)
    ((name, client),) = await _resolve_roles(realm, [ref])
    reps = await _kc_role_reps(realm, client, [name])
    mapping = f"/{realm}/groups/{group_id}/role-mappings/clients/{client['id']}"
    await keycloak.request("POST" if grant else "DELETE", mapping, json=reps)

    async def targets():
        return await member_ids(realm, await group_tree(realm, group_id)), [client]

    provision_later(realm, targets)
    audit(
        actor,
        "group.role.grant" if grant else "group.role.revoke",
        f"{realm}/{group.get('path')}",
        after={"role": f"{client['clientId']}/{name}"},
    )
    return await group_roles(realm, group_id)


async def list_members(realm: str, group_id: str, first: int, max: int) -> list[dict]:
    await get_group(realm, group_id)
    return (
        await keycloak.request(
            "GET", f"/{realm}/groups/{group_id}/members", params={"first": first, "max": min(max, 200)}
        )
    ).json()


async def set_member(actor: str, realm: str, group_id: str, user_id: str, join: bool) -> dict:
    group = await get_group(realm, group_id)
    user = await keycloak.get_user(realm, user_id)
    await keycloak.request(
        "PUT" if join else "DELETE", f"/{realm}/users/{user_id}/groups/{group_id}", expect=(204,)
    )

    async def targets():
        return [user_id], await role_clients(realm, await group_lineage(realm, group))

    provision_later(realm, targets)
    audit(
        actor,
        "group.member.add" if join else "group.member.remove",
        f"{realm}/{group.get('path')}",
        after={"user": user.get("username")},
    )
    return {"group_id": group_id, "user_id": user_id, "username": user.get("username"), "member": join}
