"""Lookups and the audit write shared by several controllers and services."""
from sqlalchemy.ext.asyncio import AsyncSession

import json
from pathlib import Path

from app.adapters import audit_manager
from app.config import Settings
from app.envelope import RbacError
from app.keycloak import keycloak
from app.models import AuditLog

_config = Settings.get_config(strict=False)

# Client attribute marking a Keycloak client as an application RBAC manages. Its root URL is the service's admin API.
MANAGED_ATTRIBUTE = "rbac.managed"
# Client attribute storing the application kind ("service" or "registry").
KIND_ATTRIBUTE = "rbac.kind"


def check_realm(realm: str) -> str:
    if realm not in _config.managed_realms:
        raise RbacError("REALM_NOT_MANAGED", f"Realm {realm} is not managed by RBAC", 404)
    return realm


def _load_app_kinds() -> dict[str, str]:
    path = Path(_config.applications_config_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_app_kind(realm: str, client_id: str, kind: str) -> None:
    """Persist "<realm>/<client_id>": "service" | "registry" to the applications config file."""
    path = Path(_config.applications_config_path)
    data = _load_app_kinds()
    data[f"{realm}/{client_id}"] = kind
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def app_kind(realm: str, client_id: str, client: dict | None = None) -> str:
    """Return "registry" or "service" from the config file, client attribute, or `registry_applications`."""
    configured = _load_app_kinds().get(f"{realm}/{client_id}")
    if configured in ("service", "registry"):
        return configured
    if client is not None:
        attr = (client.get("attributes") or {}).get(KIND_ATTRIBUTE)
        if attr in ("service", "registry"):
            return attr
    return "registry" if f"{realm}/{client_id}" in _config.registry_applications else "service"


def is_managed(client: dict) -> bool:
    return (client.get("attributes") or {}).get(MANAGED_ATTRIBUTE) == "true"


async def managed_clients(realm: str) -> list[dict]:
    """The realm's clients marked as applications, read live."""
    clients = (await keycloak.request("GET", f"/{realm}/clients", params={"max": 1000})).json()
    return [c for c in clients if is_managed(c)]


async def get_app(realm: str, client_id: str) -> dict:
    """The application's Keycloak client (uuid, enabled, description, rootUrl = admin API), read live."""
    check_realm(realm)
    client = await keycloak.find_client(realm, client_id)
    if not client or not is_managed(client):
        raise RbacError("APP_NOT_FOUND", f"Application {client_id} not found in realm {realm}", 404)
    return client


def audit(db: AsyncSession, actor: str, action: str, target: str, before: dict | None = None, after: dict | None = None) -> None:
    db.add(AuditLog(actor=actor, action=action, target=target, before=before, after=after))
    audit_manager.emit(actor, action, target, before, after)
