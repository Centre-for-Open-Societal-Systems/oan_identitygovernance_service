from typing import get_args

from fastapi import Depends
from openg2p_fastapi_common.controller import BaseController

from app import schemas
from app.adapters.registry import RegistryAdapter
from app.adapters.service import ServiceAdapter
from app.auth import OPERATOR, VIEWER, Principal, require
from app.config import Settings
from app.envelope import RbacError, ok
from app.keycloak import keycloak
from app.schemas import ApplicationCreatedOut, ApplicationOut, RoleOut
from app.services.common import app_kind, audit, check_realm, get_app, is_managed, managed_clients, save_app_kind

_config = Settings.get_config(strict=False)
CENTRAL_ADMIN_ROLE = "OAN Administrator"


class CatalogueController(BaseController):
    """An application is a Keycloak client of one service: RBAC marks it as managed and keeps the service's admin
    API URL as its root URL. Its roles are the client's roles; their permissions live in the service. Nothing about
    either is stored here."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.router.tags += ["catalogue"]
        self.router.add_api_route("/realms/list", self.list_realms, methods=["GET"])
        self.router.add_api_route("/applications/kinds", self.list_application_kinds, methods=["GET"])
        self.router.add_api_route("/applications/create", self.create_application, methods=["POST"])
        self.router.add_api_route("/applications/list", self.list_applications, methods=["GET"])
        self.router.add_api_route("/applications/{realm}/{client_id}/disable", self.disable_application, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/list", self.list_roles, methods=["GET"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/create", self.create_role, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/delete", self.delete_role, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/permissions", self.get_role_permissions, methods=["GET"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/permissions", self.set_role_permissions, methods=["POST"])

    # --- realms ---------------------------------------------------------------
    async def list_realms(self, _: Principal = Depends(require(VIEWER, OPERATOR))):
        """The realms RBAC manages: the `managed_realms` setting."""
        return ok([{"name": r} for r in _config.managed_realms])

    # --- applications -----------------------------------------------------------
    async def list_application_kinds(self, _: Principal = Depends(require(VIEWER, OPERATOR))):
        """Supported application kinds (`service` and `registry`)."""
        return ok([{"name": k} for k in get_args(schemas.AppKind)])
    async def create_application(self, body: schemas.ApplicationIn, p: Principal = Depends(require(OPERATOR))):
        """Section 3.1. Creates the service's client, or takes over an existing one: marks it as managed and sets its
        root URL to the admin API. The root URL also resolves the client's relative redirect URIs, so a client people
        log in through must not be registered. The client secret is returned once and never stored."""
        check_realm(body.realm)
        existing = await keycloak.find_client(body.realm, body.client_id)
        if existing and is_managed(body.realm, body.client_id):
            raise RbacError("APP_EXISTS", "Application already registered in this realm", 409)

        is_registry = body.kind == "registry"
        if existing:
            client_uuid = existing["id"]
            rep = {**existing, "rootUrl": body.admin_api_url}
            if body.description is not None:
                rep["description"] = body.description
            await keycloak.request("PUT", f"/{body.realm}/clients/{client_uuid}", json=rep)
        else:
            r = await keycloak.request(
                "POST", f"/{body.realm}/clients", expect=(201,),
                json={
                    "clientId": body.client_id, "description": body.description or "", "enabled": True,
                    "publicClient": is_registry, "serviceAccountsEnabled": not is_registry, "standardFlowEnabled": False,
                    "rootUrl": body.admin_api_url,
                },
            )
            client_uuid = r.headers["Location"].rsplit("/", 1)[1]

        secret: str | None = None
        if not is_registry:
            secret = (await keycloak.request("GET", f"/{body.realm}/clients/{client_uuid}/client-secret")).json().get("value")

        client = await keycloak.find_client(body.realm, body.client_id)
        try:
            pushed, note = await self._push_credentials(client, body.realm, body.client_id, secret, p.token, is_registry)
        except RbacError:
            if not existing:
                try:
                    await keycloak.request("DELETE", f"/{body.realm}/clients/{client_uuid}", expect=(204, 404))
                except RbacError:
                    pass
            else:
                try:
                    await keycloak.request("PUT", f"/{body.realm}/clients/{client_uuid}", json=existing)
                except RbacError:
                    pass
            raise

        # The operator administers the application from now on: the role is created on its own client and granted to
        # them, so a token they log in with next carries it and the service maps it to its Frappe role of that name.
        await keycloak.create_client_role(body.realm, client_uuid, CENTRAL_ADMIN_ROLE)
        if body.realm == _config.auth_realm:
            role = next(r for r in await keycloak.list_client_roles(body.realm, client_uuid) if r["name"] == CENTRAL_ADMIN_ROLE)
            await keycloak.add_client_roles(body.realm, p.sub, client_uuid, [role])

        save_app_kind(body.realm, body.client_id, body.kind)
        audit(p.username, "application.create", f"{body.realm}/{body.client_id}", after={"admin_api_url": body.admin_api_url, "kind": body.kind})
        client = await get_app(body.realm, body.client_id)
        return ok(ApplicationCreatedOut(
            **ApplicationOut.of(body.realm, client).model_dump(), client_secret=secret, credentials_pushed=pushed, credentials_note=note,
        ))

    @staticmethod
    async def _push_credentials(
        client: dict, realm: str, client_id: str, secret: str | None, token: str, is_registry: bool,
    ) -> tuple[bool, str | None]:
        """For services, require the admin API to accept credentials; registries need no secret or credential push."""
        if is_registry:
            return False, "Registries take no credentials from RBAC."
        if not secret:
            return False, "The client is public and has no secret."
        async with ServiceAdapter(client, token) as svc:
            await svc.set_credentials(realm, client_id, secret)
        return True, None

    async def list_applications(self, realm: str | None = None, kind: schemas.AppKind | None = None, _: Principal = Depends(require(VIEWER, OPERATOR))):
        realms = [check_realm(realm)] if realm else _config.managed_realms
        apps = [ApplicationOut.of(r, c) for r in realms for c in await managed_clients(r)]
        if kind is not None:
            apps = [a for a in apps if a.kind == kind]
        return ok(apps)

    async def disable_application(self, realm: str, client_id: str, p: Principal = Depends(require(OPERATOR))):
        """Disabling the Keycloak client is the enforcement: no token can be issued for it."""
        client = await get_app(realm, client_id)
        await keycloak.request("PUT", f"/{realm}/clients/{client['id']}", json={**client, "enabled": False})
        audit(p.username, "application.disable", f"{realm}/{client_id}", before={"enabled": client.get("enabled", True)}, after={"enabled": False})
        return ok(ApplicationOut.of(realm, {**client, "enabled": False}))

    # --- roles ------------------------------------------------------------------
    @staticmethod
    def _adapter(realm: str, client: dict, token: str):
        if app_kind(realm, client["clientId"]) == "registry":
            return RegistryAdapter(client, token)
        return ServiceAdapter(client, token)

    async def list_roles(self, realm: str, client_id: str, _: Principal = Depends(require(VIEWER, OPERATOR))):
        """The client roles of the application in Keycloak, whoever created them."""
        client = await get_app(realm, client_id)
        reps = await keycloak.list_client_roles(realm, client["id"])
        return ok([RoleOut(client_id=client_id, name=r["name"], description=r.get("description")) for r in reps])

    async def create_role(self, realm: str, client_id: str, body: schemas.RoleIn, p: Principal = Depends(require(OPERATOR))):
        """Section 3.2: the service/registry creates the role; registries also mirror the role into Keycloak."""
        client = await get_app(realm, client_id)
        if not client.get("enabled", True):
            raise RbacError("APP_NOT_ACTIVE", "Application is disabled in Keycloak", 409)
        async with self._adapter(realm, client, p.token) as svc:
            await svc.create_role(body.name)
        if app_kind(realm, client_id) == "registry":
            await keycloak.create_client_role(realm, client["id"], body.name)
        audit(p.username, "role.create", f"{realm}/{client_id}/{body.name}")
        rep = next((r for r in await keycloak.list_client_roles(realm, client["id"]) if r["name"] == body.name), None)
        if not rep:
            raise RbacError(
                "KEYCLOAK_ROLE_MISSING",
                f"{client_id} created {body.name} but not in its Keycloak client; set admin_client_id and "
                "admin_client_secret on the service's login option",
                502,
            )
        return ok(RoleOut(client_id=client_id, name=rep["name"], description=rep.get("description")))

    async def delete_role(self, realm: str, client_id: str, name: str, p: Principal = Depends(require(OPERATOR))):
        """The service/registry deletes the role and its Keycloak client role."""
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            await svc.delete_role(name)
        if app_kind(realm, client_id) == "registry":
            await keycloak.request("DELETE", f"/{realm}/clients/{client['id']}/roles/{name}", expect=(204, 404))
        audit(p.username, "role.delete", f"{realm}/{client_id}/{name}")
        return ok({"client_id": client_id, "name": name})

    async def get_role_permissions(self, realm: str, client_id: str, name: str, resource: str | None = None, p: Principal = Depends(require(VIEWER, OPERATOR))):
        """Read live from the managed service or registry; `resource` limits it to one doctype/resource."""
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            return ok(await svc.get_permissions(name, resource))

    async def set_role_permissions(self, realm: str, client_id: str, name: str, body: schemas.RolePermissionsIn, p: Principal = Depends(require(OPERATOR))):
        """Section 3.3: the service/registry decides what may be granted and is the source of truth for what is."""
        pairs = sorted({(x.resource, x.action, x.permlevel) for x in body.permissions})
        wanted = [{"resource": r, "action": a, "permlevel": l} for r, a, l in pairs]
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            before = await svc.get_permissions(name)
            await svc.set_permissions(name, wanted)
        audit(p.username, "role.permissions.set", f"{realm}/{client_id}/{name}", before={"count": len(before)}, after={"permissions": pairs})
        return ok(wanted)
