import logging

from fastapi import Depends
from openg2p_fastapi_common.controller import BaseController

from app import schemas
from app.auth import READ_USERS, WRITE_USERS, Principal, require
from app.envelope import RbacError, ok
from app.keycloak import keycloak
from app.schemas import GroupOut, UserOut
from app.services import users as users_svc
from app.services.common import check_realm, managed_clients

_logger = logging.getLogger(__name__)


class UsersController(BaseController):
    """Users are read from and written to Keycloak; `realm` selects which one."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.router.tags += ["users"]
        self.router.prefix = "/users"
        self.router.add_api_route("/create", self.create_user, methods=["POST"])
        self.router.add_api_route("/bulk-create", self.bulk_create, methods=["POST"])
        self.router.add_api_route("/list", self.list_users, methods=["GET"])
        self.router.add_api_route("/{user_id}/roles", self.user_roles, methods=["GET"])
        self.router.add_api_route("/{user_id}/groups", self.user_groups, methods=["GET"])
        self.router.add_api_route("/{user_id}/disable", self.disable, methods=["POST"])
        self.router.add_api_route("/{user_id}/enable", self.enable, methods=["POST"])
        self.router.add_api_route("/{user_id}/update", self.update_user, methods=["POST"])
        self.router.add_api_route("/{user_id}/delete", self.delete_user, methods=["POST"])
        self.router.add_api_route("/{user_id}/reset-password", self.reset_password, methods=["POST"])
        self.router.add_api_route("/{user_id}/roles/grant", self.grant, methods=["POST"])
        self.router.add_api_route("/{user_id}/roles/revoke", self.revoke, methods=["POST"])
        self.router.add_api_route("/{user_id}/roles/set", self.set_roles, methods=["POST"])

    async def create_user(self, body: schemas.UserIn, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.create_user(p.username, body.model_dump()))

    async def bulk_create(self, body: schemas.BulkUsersIn, p: Principal = Depends(require(*WRITE_USERS))):
        """Per-row result; one bad row never aborts the rest. Re-running is safe (Keycloak 409 -> existing user)."""
        results = []
        for row in body.users:
            try:
                results.append({"username": row.username, "status": "ok", "user": await users_svc.create_user(p.username, row.model_dump())})
            except RbacError as e:
                _logger.warning("Bulk create of %s failed: %s %s", row.username, e.code, e.message)
                results.append({"username": row.username, "status": "error", "error_code": e.code, "error": e.message})
        return ok(results)

    async def reset_password(self, user_id: str, realm: str, body: schemas.PasswordResetIn, p: Principal = Depends(require(*WRITE_USERS))):
        """A new temporary password, to be changed at the next login. Empty `password`: one is generated and returned once."""
        return ok(await users_svc.reset_password(p.username, realm, user_id, body.password))

    async def list_users(
        self, realm: str, search: str | None = None, first: int = 0, max: int = 50,
        client: str | None = None, role: str | None = None, _: Principal = Depends(require(*READ_USERS)),
    ):
        """One page of users. `client` (and `role`) keep only the users who hold a role on that application."""
        check_realm(realm)
        if role and not client:
            raise RbacError("CLIENT_REQUIRED", "role needs client: a role belongs to an application", 400)
        if not client:
            params = {"first": first, "max": min(max, 200), **({"search": search} if search else {})}
            reps = (await keycloak.request("GET", f"/{realm}/users", params=params)).json()
            return ok([UserOut.of(u) for u in reps])
        needle = (search or "").strip().lower()
        holders = [
            u for u in await users_svc.users_holding(realm, client, role)
            if not needle or any(needle in str(u.get(k) or "").lower() for k in ("username", "email", "firstName", "lastName"))
        ]
        return ok([UserOut.of(u) for u in holders[first:first + min(max, 200)]])

    async def user_roles(self, user_id: str, realm: str, _: Principal = Depends(require(*READ_USERS))):
        """Client roles the user holds in each managed application, read live from Keycloak."""
        out = []
        for client in await managed_clients(check_realm(realm)):
            held = (await keycloak.request("GET", f"/{realm}/users/{user_id}/role-mappings/clients/{client['id']}")).json()
            if held:
                out.append({"client_id": client["clientId"], "roles": sorted(r["name"] for r in held)})
        return ok(out)

    async def disable(self, user_id: str, realm: str, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.set_status(p.username, realm, user_id, False))

    async def enable(self, user_id: str, realm: str, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.set_status(p.username, realm, user_id, True))

    async def update_user(self, user_id: str, realm: str, body: schemas.UserUpdateIn, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.update_user(p.username, realm, user_id, body.model_dump()))

    async def delete_user(self, user_id: str, realm: str, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.delete_user(p.username, realm, user_id))

    async def user_groups(self, user_id: str, realm: str, _: Principal = Depends(require(*READ_USERS))):
        """The groups the user is a member of, read live from Keycloak. Add or remove one with /groups/{id}/members/add or /remove."""
        reps = (await keycloak.request("GET", f"/{check_realm(realm)}/users/{user_id}/groups")).json()
        return ok([GroupOut.of(g) for g in reps])

    async def grant(self, user_id: str, realm: str, body: schemas.RoleAssignIn, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.assign_role(p.username, realm, user_id, body.model_dump(), True))

    async def set_roles(self, user_id: str, realm: str, body: schemas.UserRolesSetIn, p: Principal = Depends(require(*WRITE_USERS))):
        """The user's roles in each listed application become exactly the given ones, validated before any change."""
        return ok(await users_svc.set_roles(p.username, check_realm(realm), user_id, body.model_dump()["clients"]))

    async def revoke(self, user_id: str, realm: str, body: schemas.RoleAssignIn, p: Principal = Depends(require(*WRITE_USERS))):
        return ok(await users_svc.assign_role(p.username, realm, user_id, body.model_dump(), False))
