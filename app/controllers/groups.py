from fastapi import Depends
from openg2p_fastapi_common.controller import BaseController

from app import schemas
from app.auth import READ_USERS, WRITE_USERS, Principal, require
from app.envelope import ok
from app.keycloak import keycloak
from app.schemas import GroupOut, UserOut
from app.services import groups as groups_svc
from app.services.common import check_realm


class GroupsController(BaseController):
    """Keycloak groups of a realm. A group holds the client roles of onboarded applications; its members inherit
    them, so assigning a user to a group grants the group's roles."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.router.tags += ["groups"]
        self.router.prefix = "/groups"
        self.router.add_api_route("/create", self.create_group, methods=["POST"])
        self.router.add_api_route("/list", self.list_groups, methods=["GET"])
        self.router.add_api_route("/{group_id}", self.get_group, methods=["GET"])
        self.router.add_api_route("/{group_id}/update", self.update_group, methods=["POST"])
        self.router.add_api_route("/{group_id}/delete", self.delete_group, methods=["POST"])
        self.router.add_api_route("/{group_id}/roles", self.group_roles, methods=["GET"])
        self.router.add_api_route("/{group_id}/roles/grant", self.grant, methods=["POST"])
        self.router.add_api_route("/{group_id}/roles/revoke", self.revoke, methods=["POST"])
        self.router.add_api_route("/{group_id}/members", self.members, methods=["GET"])
        self.router.add_api_route("/{group_id}/members/add", self.add_member, methods=["POST"])
        self.router.add_api_route("/{group_id}/members/remove", self.remove_member, methods=["POST"])

    async def create_group(self, body: schemas.GroupIn, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await groups_svc.create_group(p.username, body.realm, body.name, body.parent_id))

    async def list_groups(
        self,
        realm: str,
        search: str | None = None,
        first: int = 0,
        max: int = 50,
        _: Principal = Depends(require(*READ_USERS)),
    ):
        params = {
            "first": first,
            "max": min(max, 200),
            "briefRepresentation": "true",
            **({"search": search} if search else {}),
        }
        reps = (await keycloak.request("GET", f"/{check_realm(realm)}/groups", params=params)).json()
        return ok([GroupOut.of(g) for g in reps])

    async def get_group(self, group_id: str, realm: str, _: Principal = Depends(require(*READ_USERS))):
        return ok(GroupOut.of(await groups_svc.get_group(realm, group_id)))

    async def update_group(
        self,
        group_id: str,
        realm: str,
        body: schemas.GroupUpdateIn,
        p: Principal = Depends(require(*WRITE_USERS)),
    ):
        return ok(await groups_svc.update_group(p.username, realm, group_id, body.name))

    async def delete_group(self, group_id: str, realm: str, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await groups_svc.delete_group(p.username, realm, group_id))

    async def group_roles(self, group_id: str, realm: str, _: Principal = Depends(require(*READ_USERS))):
        """Client roles the group holds in each onboarded application, read live from Keycloak."""
        return ok(await groups_svc.group_roles(check_realm(realm), group_id))

    async def grant(
        self,
        group_id: str,
        realm: str,
        body: schemas.RoleAssignIn,
        p: Principal = Depends(require(*WRITE_USERS)),
    ):
        """Give the group a client role of an onboarded application; its members inherit it."""
        return ok(await groups_svc.assign_role(p.username, realm, group_id, body.model_dump(), True))

    async def revoke(
        self,
        group_id: str,
        realm: str,
        body: schemas.RoleAssignIn,
        p: Principal = Depends(require(*WRITE_USERS)),
    ):
        return ok(await groups_svc.assign_role(p.username, realm, group_id, body.model_dump(), False))

    async def members(
        self,
        group_id: str,
        realm: str,
        first: int = 0,
        max: int = 50,
        _: Principal = Depends(require(*READ_USERS)),
    ):
        return ok(
            [UserOut.of(u) for u in await groups_svc.list_members(check_realm(realm), group_id, first, max)]
        )

    async def add_member(
        self,
        group_id: str,
        realm: str,
        body: schemas.GroupMemberIn,
        p: Principal = Depends(require(*WRITE_USERS)),
    ):
        """Put the user in the group, so they hold the roles the group holds."""
        return ok(await groups_svc.set_member(p.username, check_realm(realm), group_id, body.user_id, True))

    async def remove_member(
        self,
        group_id: str,
        realm: str,
        body: schemas.GroupMemberIn,
        p: Principal = Depends(require(*WRITE_USERS)),
    ):
        return ok(await groups_svc.set_member(p.username, check_realm(realm), group_id, body.user_id, False))
