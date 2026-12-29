"""Finishing a service's registration: its `OAN Administrator` client role and who holds it.
Everything is done with the signed-in operator's own token."""

from app.config import Settings
from app.keycloak import keycloak
from app.services.provisioning import provision_later

_config = Settings.get_config(strict=False)
CENTRAL_ADMIN_ROLE = "OAN Administrator"


async def grant_central_admin(realm: str, client_uuid: str, operator_id: str) -> None:
    """Create `OAN Administrator` on the client and grant it to the operator, who needs it to call the service's
    `/v1/admin/*`. The grant only works in the realm the operator's account lives in. Idempotent."""
    role = await keycloak.client_role(realm, client_uuid, CENTRAL_ADMIN_ROLE)
    if realm == _config.auth_realm:
        await keycloak.add_client_roles(realm, operator_id, client_uuid, [role])

        async def targets():
            return [operator_id], [(await keycloak.request("GET", f"/{realm}/clients/{client_uuid}")).json()]

        provision_later(realm, targets)
