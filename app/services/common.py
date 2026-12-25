"""Lookups and the audit write shared by several controllers and services."""

import json
import logging
from pathlib import Path

from app.adapters import audit_manager
from app.config import Settings
from app.envelope import RbacError
from app.keycloak import keycloak

_config = Settings.get_config(strict=False)
_logger = logging.getLogger(__name__)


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
    except (OSError, json.JSONDecodeError) as e:
        _logger.error("Cannot read %s, so every application is treated as a service: %s", path, e)
        return {}


def save_app_kind(realm: str, client_id: str, kind: str) -> None:
    """Persist "<realm>/<client_id>": "service" | "registry" to the applications config file."""
    path = Path(_config.applications_config_path)
    data = _load_app_kinds()
    data[f"{realm}/{client_id}"] = kind
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def remove_app_kind(realm: str, client_id: str) -> None:
    """Remove "<realm>/<client_id>" from the applications config file if present."""
    path = Path(_config.applications_config_path)
    data = _load_app_kinds()
    if f"{realm}/{client_id}" in data:
        del data[f"{realm}/{client_id}"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def app_kind(realm: str, client_id: str) -> str:
    """Return "registry" or "service" from the config file, falling back to `registry_applications`."""
    configured = _load_app_kinds().get(f"{realm}/{client_id}")
    if configured in ("service", "registry"):
        return configured
    return "registry" if f"{realm}/{client_id}" in _config.registry_applications else "service"


def is_managed(realm: str, client_id: str) -> bool:
    key = f"{realm}/{client_id}"
    return key in _load_app_kinds() or key in _config.registry_applications


_BUILTIN_KEYCLOAK_CLIENTS = frozenset(
    {
        "account",
        "account-console",
        "admin-cli",
        "broker",
        "realm-management",
        "security-admin-console",
    }
)


async def managed_clients(realm: str) -> list[dict]:
    """The realm's clients registered in applications.json (or registry_applications), read live."""
    app_kinds = _load_app_kinds()
    clients = (await keycloak.request("GET", f"/{realm}/clients", params={"max": 1000})).json()
    return [
        c
        for c in clients
        if f"{realm}/{c['clientId']}" in app_kinds
        or f"{realm}/{c['clientId']}" in _config.registry_applications
    ]


async def unmanaged_clients(realm: str) -> list[dict]:
    """The realm's non-system Keycloak clients not yet registered in central RBAC."""
    excluded = _BUILTIN_KEYCLOAK_CLIENTS | {_config.keycloak_client_id, _config.auth_client_id}
    clients = (await keycloak.request("GET", f"/{realm}/clients", params={"max": 1000})).json()
    return [
        c
        for c in clients
        if c.get("clientId") and c["clientId"] not in excluded and not is_managed(realm, c["clientId"])
    ]


async def get_app(realm: str, client_id: str) -> dict:
    """The application's Keycloak client (uuid, enabled, description, rootUrl = admin API), read live."""
    check_realm(realm)
    client = await keycloak.find_client(realm, client_id)
    if not client or not is_managed(realm, client_id):
        raise RbacError("APP_NOT_FOUND", f"Application {client_id} not found in realm {realm}", 404)
    return client


def audit(
    actor: str, action: str, target: str, before: dict | None = None, after: dict | None = None
) -> None:
    audit_manager.emit(actor, action, target, before, after)
