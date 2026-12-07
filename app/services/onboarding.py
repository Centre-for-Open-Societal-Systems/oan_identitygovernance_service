"""Finishing a service's registration: its `OAN Administrator` client role, who holds it, and its admin credentials.
Everything is done with the signed-in operator's own token."""

from app.adapters.service import ServiceAdapter
from app.config import Settings
from app.keycloak import keycloak

_config = Settings.get_config(strict=False)
CENTRAL_ADMIN_ROLE = "OAN Administrator"


async def grant_central_admin(realm: str, client_uuid: str, operator_id: str) -> None:
    """Create `OAN Administrator` on the client and grant it to the operator, who needs it to call the service's
    `/v1/admin/*`. The grant only works in the realm the operator's account lives in. Idempotent."""
    role = await keycloak.client_role(realm, client_uuid, CENTRAL_ADMIN_ROLE)
    if realm == _config.auth_realm:
        await keycloak.add_client_roles(realm, operator_id, client_uuid, [role])


async def push_credentials(client: dict, realm: str, secret: str, token: str) -> None:
    """Hand the client's own credentials to the service, as the operator."""
    async with ServiceAdapter(client, token) as svc:
        await svc.set_credentials(realm, client["clientId"], secret)
