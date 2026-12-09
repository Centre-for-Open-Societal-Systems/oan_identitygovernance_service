import logging
from typing import get_args

from fastapi import Depends
from openg2p_fastapi_common.controller import BaseController

from app import schemas
from app.adapters.registry import RegistryAdapter
from app.adapters.service import ServiceAdapter, _service_admin_url, discover_application
from app.auth import READ_CLIENTS, WRITE_CLIENTS, WRITE_USERS, Principal, require
from app.config import Settings
from app.envelope import RbacError, ok
from app.keycloak import keycloak
from app.schemas import ApplicationCreatedOut, ApplicationOut, ApplicationUpdateIn, RoleOut, SyncRegistriesIn, SyncRegistriesOut, UnregisteredApplicationOut
from app.services.common import app_kind, audit, check_realm, get_app, is_managed, managed_clients, remove_app_kind, save_app_kind, unmanaged_clients
from app.services.onboarding import grant_central_admin, push_credentials

_config = Settings.get_config(strict=False)
_logger = logging.getLogger(__name__)


class CatalogueController(BaseController):
    """An application is a Keycloak client of one service: RBAC marks it as managed and keeps the service's admin
    API URL as its root URL. Its roles are the client's roles; their permissions live in the service. Nothing about
    either is stored here."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.router.tags += ["catalogue"]
        self.router.add_api_route("/realms/list", self.list_realms, methods=["GET"])
        self.router.add_api_route("/applications/kinds", self.list_application_kinds, methods=["GET"])
        self.router.add_api_route("/applications/discover", self.discover, methods=["GET"])
        self.router.add_api_route("/applications/create", self.create_application, methods=["POST"])
        self.router.add_api_route("/applications/list", self.list_applications, methods=["GET"])
        self.router.add_api_route("/applications/unregistered", self.list_unregistered_applications, methods=["GET"])
        self.router.add_api_route("/applications/sync-registries", self.sync_registries, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/disable", self.disable_application, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/enable", self.enable_application, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/update", self.update_application, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/delete", self.delete_application, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/credentials/push", self.push_application_credentials, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/list", self.list_roles, methods=["GET"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/create", self.create_role, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/delete", self.delete_role, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/permissions", self.get_role_permissions, methods=["GET"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/permissions", self.set_role_permissions, methods=["POST"])
        self.router.add_api_route("/applications/{realm}/{client_id}/roles/{name}/permissions/delete", self.delete_role_permissions, methods=["POST"])

    # --- realms ---------------------------------------------------------------
    async def list_realms(self, _: Principal = Depends(require(*READ_CLIENTS))):
        """The realms RBAC manages: the `managed_realms` setting."""
        return ok([{"name": r} for r in _config.managed_realms])

    # --- applications -----------------------------------------------------------
    async def list_application_kinds(self, _: Principal = Depends(require(*READ_CLIENTS))):
        """Supported application kinds (`service` and `registry`)."""
        return ok([{"name": k} for k in get_args(schemas.AppKind)])

    async def discover(self, admin_api_url: str, realm: str | None = None, _: Principal = Depends(require(*WRITE_CLIENTS))):
        """The client a service manages in `realm`, from its own login options, so onboarding needs only its URL."""
        realm = check_realm(realm or _config.auth_realm)
        return ok({"realm": realm, "client_id": await discover_application(admin_api_url, realm)})

    async def create_application(self, body: schemas.ApplicationIn, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Section 3.1. Creates the service's client, or takes over an existing one: marks it as managed and sets its
        root URL to the admin API. The root URL also resolves the client's relative redirect URIs, so a client people
        log in through must not be registered. The client secret is returned once and never stored."""
        check_realm(body.realm)
        if body.kind == "service" and not p.roles.intersection(WRITE_USERS):
            raise RbacError("FORBIDDEN", "Onboarding a service also grants the operator its admin role, which needs manage-users", 403)
        if body.kind == "registry" and not body.client_id:
            raise RbacError("CLIENT_ID_REQUIRED", "A registry needs a client_id", 422)
        if body.kind == "service":
            try:
                found = await discover_application(body.admin_api_url, body.realm)
            except RbacError as e:
                # A service that does not report its client for this realm can still be onboarded when the caller names it.
                if e.code not in ("DISCOVERY_UNSUPPORTED", "NO_REALM_LOGIN_OPTION", "NO_APPLICATION") or not body.client_id:
                    raise
                _logger.info("Discovery found no client for %s (%s); onboarding with client_id %s", body.admin_api_url, e.code, body.client_id)
            else:
                if body.client_id and body.client_id != found:
                    raise RbacError("CLIENT_ID_MISMATCH", f"The service manages '{found}' in {body.realm}, not '{body.client_id}'", 409)
                body.client_id = found
        existing = await keycloak.find_client(body.realm, body.client_id)
        if existing and is_managed(body.realm, body.client_id):
            raise RbacError("APP_EXISTS", "Application already registered in this realm", 409)

        is_registry = body.kind == "registry"
        admin_api_url = body.admin_api_url.rstrip("/") if is_registry else _service_admin_url(body.admin_api_url)
        if is_registry:
            async with RegistryAdapter({"clientId": body.client_id, "rootUrl": admin_api_url}, p.token) as reg:
                await reg.ensure_application(description=body.description)
        if existing:
            client_uuid = existing["id"]
            rep = {**existing, "rootUrl": admin_api_url}
            if body.description is not None:
                rep["description"] = body.description
            await keycloak.request("PUT", f"/{body.realm}/clients/{client_uuid}", json=rep)
        else:
            r = await keycloak.request(
                "POST", f"/{body.realm}/clients", expect=(201,),
                json={
                    "clientId": body.client_id, "description": body.description or "", "enabled": True,
                    "publicClient": is_registry, "serviceAccountsEnabled": not is_registry, "standardFlowEnabled": False,
                    "rootUrl": admin_api_url,
                },
            )
            client_uuid = r.headers["Location"].rsplit("/", 1)[1]

        secret: str | None = None
        if not is_registry:
            secret = (await keycloak.request("GET", f"/{body.realm}/clients/{client_uuid}/client-secret")).json().get("value")

        client = await keycloak.find_client(body.realm, body.client_id)
        try:
            # Services authorize `/v1/admin/*` with OAN Administrator on their own client, so the role and the grant
            # come before the credentials push. Registries use IAM_ADMIN on iam-staff-ui.
            if is_registry:
                pushed, note = False, "Registries take no credentials from RBAC."
            else:
                await grant_central_admin(body.realm, client_uuid, p.sub)
                pushed, note = await self._push_credentials(client, body.realm, secret, p.token)
        except RbacError as e:
            _logger.warning("Onboarding %s/%s failed (%s); %s the client", body.realm, body.client_id, e.code, "removing" if not existing else "restoring")
            if not existing:
                try:
                    await keycloak.request("DELETE", f"/{body.realm}/clients/{client_uuid}", expect=(204, 404))
                except RbacError as e2:
                    _logger.error("Could not remove the client %s/%s after the failed onboarding: %s", body.realm, body.client_id, e2.message)
            else:
                try:
                    await keycloak.request("PUT", f"/{body.realm}/clients/{client_uuid}", json=existing)
                except RbacError as e2:
                    _logger.error("Could not restore the client %s/%s after the failed onboarding: %s", body.realm, body.client_id, e2.message)
            raise

        save_app_kind(body.realm, body.client_id, body.kind)
        audit(p.username, "application.create", f"{body.realm}/{body.client_id}", after={"admin_api_url": admin_api_url, "kind": body.kind})
        client = await get_app(body.realm, body.client_id)
        return ok(ApplicationCreatedOut(
            **ApplicationOut.of(body.realm, client).model_dump(), client_secret=secret, credentials_pushed=pushed, credentials_note=note,
        ))

    @staticmethod
    async def _push_credentials(client: dict, realm: str, secret: str | None, token: str) -> tuple[bool, str | None]:
        """The operator's token may predate the `OAN Administrator` grant, so a refusal is reported, not fatal: the
        operator logs in again and pushes with `POST .../credentials/push`."""
        if not secret:
            return False, "The client is public and has no secret."
        try:
            await push_credentials(client, realm, secret, token)
        except RbacError as e:
            _logger.warning("Service refused the credentials of %s/%s: %s %s", realm, client["clientId"], e.code, e.message)
            return False, f"The service refused the credentials ({e}). Sign in again and push them."
        return True, None

    @staticmethod
    async def _iam_application_names(iam_staff_url: str | None, token: str) -> set[str] | None:
        if not iam_staff_url:
            return None
        try:
            async with RegistryAdapter({"clientId": _config.keycloak_client_id, "rootUrl": iam_staff_url}, token) as reg:
                return await reg.list_application_mnemonics()
        except RbacError as e:
            _logger.warning("Could not list the applications in IAM at %s: %s %s", iam_staff_url, e.code, e.message)
            return None

    async def list_applications(self, realm: str | None = None, kind: schemas.AppKind | None = None, _: Principal = Depends(require(*READ_CLIENTS))):
        realms = [check_realm(realm)] if realm else _config.managed_realms
        apps = [ApplicationOut.of(r, c) for r in realms for c in await managed_clients(r)]
        if kind is not None:
            apps = [a for a in apps if a.kind == kind]
        return ok(apps)

    async def list_unregistered_applications(self, realm: str | None = None, iam_staff_url: str | None = None, p: Principal = Depends(require(*READ_CLIENTS))):
        """Keycloak clients in managed realms not yet onboarded in central RBAC."""
        realms = [check_realm(realm)] if realm else _config.managed_realms
        iam_names = await self._iam_application_names(iam_staff_url, p.token)
        out: list[UnregisteredApplicationOut] = []
        for r in realms:
            for c in await unmanaged_clients(r):
                cid = c["clientId"]
                suggested: schemas.AppKind | None = None
                admin_url = c.get("rootUrl") or None
                if iam_names is not None:
                    suggested = "registry" if cid in iam_names else "service"
                    if suggested == "registry" and not admin_url:
                        admin_url = iam_staff_url
                out.append(UnregisteredApplicationOut(
                    realm=r, client_id=cid, admin_api_url=admin_url,
                    description=c.get("description") or None, enabled=c.get("enabled", True),
                    suggested_kind=suggested,
                ))
        return ok(out)

    async def sync_registries(self, body: SyncRegistriesIn, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Onboard all active registry applications from IAM that have a matching Keycloak client."""
        realm = check_realm(body.realm or _config.auth_realm)
        iam_url = body.admin_api_url.rstrip("/")

        async with RegistryAdapter({"clientId": _config.keycloak_client_id, "rootUrl": iam_url}, p.token) as reg:
            iam_apps = await reg.list_registry_applications()

        clients = (await keycloak.request("GET", f"/{realm}/clients", params={"max": 1000})).json()
        by_cid = {c["clientId"]: c for c in clients if c.get("clientId")}

        synced: list[ApplicationOut] = []
        already_managed: list[str] = []
        skipped: list[str] = []

        for app in iam_apps:
            cid = app["application_mnemonic"]
            client = by_cid.get(cid)
            if not client:
                skipped.append(cid)
                continue
            if is_managed(realm, cid):
                already_managed.append(cid)
                continue
            rep = {**client, "rootUrl": iam_url}
            if not rep.get("description") and app.get("application_description"):
                rep["description"] = app["application_description"]
            await keycloak.request("PUT", f"/{realm}/clients/{client['id']}", json=rep)
            save_app_kind(realm, cid, "registry")
            audit(p.username, "application.sync", f"{realm}/{cid}", after={"admin_api_url": iam_url, "kind": "registry"})
            synced.append(ApplicationOut.of(realm, rep))

        return ok(SyncRegistriesOut(synced=synced, already_managed=already_managed, skipped=skipped))

    async def _set_application_enabled(self, realm: str, client_id: str, enabled: bool, p: Principal):
        client = await get_app(realm, client_id)
        await keycloak.request("PUT", f"/{realm}/clients/{client['id']}", json={**client, "enabled": enabled})
        action = "application.enable" if enabled else "application.disable"
        audit(p.username, action, f"{realm}/{client_id}", before={"enabled": client.get("enabled", True)}, after={"enabled": enabled})
        return ok(ApplicationOut.of(realm, {**client, "enabled": enabled}))

    async def disable_application(self, realm: str, client_id: str, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Disabling the Keycloak client is the enforcement: no token can be issued for it."""
        return await self._set_application_enabled(realm, client_id, False, p)

    async def enable_application(self, realm: str, client_id: str, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Re-enable a disabled application's Keycloak client."""
        return await self._set_application_enabled(realm, client_id, True, p)

    async def update_application(self, realm: str, client_id: str, body: ApplicationUpdateIn, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Update an application's description or admin API URL (and IAM metadata for registries)."""
        client = await get_app(realm, client_id)
        rep = {**client}
        if body.admin_api_url is not None:
            rep["rootUrl"] = body.admin_api_url.rstrip("/") if app_kind(realm, client_id) == "registry" else _service_admin_url(body.admin_api_url)
        if body.description is not None:
            rep["description"] = body.description
        if app_kind(realm, client_id) == "registry" and body.description is not None:
            async with RegistryAdapter(rep, p.token) as reg:
                await reg.update_application(description=body.description)
        await keycloak.request("PUT", f"/{realm}/clients/{client['id']}", json=rep)
        audit(p.username, "application.update", f"{realm}/{client_id}", after=body.model_dump(exclude_none=True))
        return ok(ApplicationOut.of(realm, rep))

    async def delete_application(self, realm: str, client_id: str, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Delete an application from IAM (if registry), Keycloak, and central RBAC."""
        client = await get_app(realm, client_id)
        if app_kind(realm, client_id) == "registry":
            async with RegistryAdapter(client, p.token) as reg:
                await reg.delete_application()
        await keycloak.request("DELETE", f"/{realm}/clients/{client['id']}", expect=(204, 404))
        remove_app_kind(realm, client_id)
        audit(p.username, "application.delete", f"{realm}/{client_id}", before={"client_id": client_id})
        return ok({"realm": realm, "client_id": client_id, "deleted": True})

    async def push_application_credentials(self, realm: str, client_id: str, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Hand the service its Keycloak client credentials again, with the operator's current token."""
        client = await get_app(realm, client_id)
        if app_kind(realm, client_id) == "registry":
            raise RbacError("NOT_A_SERVICE", "Registries take no credentials from RBAC", 409)
        secret = (await keycloak.request("GET", f"/{realm}/clients/{client['id']}/client-secret")).json().get("value")
        if not secret:
            raise RbacError("NO_SECRET", "The client is public and has no secret", 409)
        await push_credentials(client, realm, secret, p.token)
        audit(p.username, "application.credentials.push", f"{realm}/{client_id}")
        return ok({"realm": realm, "client_id": client_id, "credentials_pushed": True})

    # --- roles ------------------------------------------------------------------
    @staticmethod
    def _adapter(realm: str, client: dict, token: str):
        if app_kind(realm, client["clientId"]) == "registry":
            return RegistryAdapter(client, token)
        return ServiceAdapter(client, token)

    async def list_roles(self, realm: str, client_id: str, _: Principal = Depends(require(*READ_CLIENTS))):
        """The client roles of the application in Keycloak, whoever created them."""
        client = await get_app(realm, client_id)
        reps = await keycloak.list_client_roles(realm, client["id"])
        return ok([RoleOut(client_id=client_id, name=r["name"], description=r.get("description")) for r in reps])

    @staticmethod
    async def _find_role(realm: str, client: dict, name: str) -> dict | None:
        return next((r for r in await keycloak.list_client_roles(realm, client["id"]) if r["name"] == name), None)

    async def create_role(self, realm: str, client_id: str, body: schemas.RoleIn, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Section 3.2: the service/registry creates the role; registries also mirror the role into Keycloak."""
        client = await get_app(realm, client_id)
        if not client.get("enabled", True):
            raise RbacError("APP_NOT_ACTIVE", "Application is disabled in Keycloak", 409)
        async with self._adapter(realm, client, p.token) as svc:
            await svc.create_role(body.name)
        if app_kind(realm, client_id) == "registry":
            await keycloak.create_client_role(realm, client["id"], body.name)
        audit(p.username, "role.create", f"{realm}/{client_id}/{body.name}")
        rep = await self._find_role(realm, client, body.name)
        if not rep:
            # The service did not mirror the role (its admin client is unset or unusable), so write it with the operator's token.
            _logger.warning(
                "%s/%s created role %s but did not mirror it into Keycloak; creating it as %s. Check the service's admin_client_id/admin_client_secret.",
                realm, client_id, body.name, p.username,
            )
            await keycloak.create_client_role(realm, client["id"], body.name)
            audit(p.username, "role.create.keycloak_fallback", f"{realm}/{client_id}/{body.name}")
            rep = await self._find_role(realm, client, body.name)
        if not rep:
            raise RbacError(
                "KEYCLOAK_ROLE_MISSING",
                f"{client_id} created {body.name} but it is not in its Keycloak client, and creating it with your token failed",
                502,
            )
        return ok(RoleOut(client_id=client_id, name=rep["name"], description=rep.get("description")))

    async def delete_role(self, realm: str, client_id: str, name: str, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """The service/registry deletes the role and its Keycloak client role."""
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            await svc.delete_role(name)
        if app_kind(realm, client_id) == "registry":
            await keycloak.request("DELETE", f"/{realm}/clients/{client['id']}/roles/{name}", expect=(204, 404))
        audit(p.username, "role.delete", f"{realm}/{client_id}/{name}")
        return ok({"client_id": client_id, "name": name})

    async def get_role_permissions(self, realm: str, client_id: str, name: str, resource: str | None = None, p: Principal = Depends(require(*READ_CLIENTS))):
        """Read live from the managed service or registry; `resource` limits it to one doctype/resource."""
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            return ok(await svc.get_permissions(name, resource))

    async def set_role_permissions(self, realm: str, client_id: str, name: str, body: schemas.RolePermissionsIn, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Section 3.3: the service/registry decides what may be granted and is the source of truth for what is."""
        pairs = sorted({(x.resource, x.action, x.permlevel) for x in body.permissions})
        wanted = [{"resource": r, "action": a, "permlevel": l} for r, a, l in pairs]
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            before = await svc.get_permissions(name)
            await svc.set_permissions(name, wanted)
        audit(p.username, "role.permissions.set", f"{realm}/{client_id}/{name}", before={"count": len(before)}, after={"permissions": pairs})
        return ok(wanted)

    async def delete_role_permissions(self, realm: str, client_id: str, name: str, p: Principal = Depends(require(*WRITE_CLIENTS))):
        """Clear all permissions for a role in the service or registry."""
        client = await get_app(realm, client_id)
        async with self._adapter(realm, client, p.token) as svc:
            before = await svc.get_permissions(name)
            await svc.set_permissions(name, [])
        audit(p.username, "role.permissions.delete", f"{realm}/{client_id}/{name}", before={"count": len(before)})
        return ok([])
