"""User writes shared by the single and bulk endpoints. Users live in Keycloak; nothing about a user is stored here."""

import secrets
import string

from app.envelope import RbacError
from app.keycloak import keycloak
from app.schemas import UserCreatedOut, UserOut
from app.services.common import audit, check_realm, get_app


async def _resolve_roles(realm: str, refs: list[dict]) -> list[tuple[str, dict]]:
    """(name, application client) per reference, in the user's realm. Whether the role exists is Keycloak's answer,
    checked when it is mapped."""
    return [(ref["name"], await get_app(realm, ref["client_id"])) for ref in refs]


async def _kc_role_reps(realm: str, client: dict, names: list[str]) -> list[dict]:
    by_name = {r["name"]: r for r in await keycloak.list_client_roles(realm, client["id"])}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise RbacError("KEYCLOAK_ROLE_MISSING", f"Roles missing in Keycloak client {client['clientId']}: {missing}", 409)
    return [by_name[n] for n in names]


def generate_password(length: int = 16) -> str:
    """A random password with at least one lower-case letter, upper-case letter, digit and symbol."""
    pools = (string.ascii_lowercase, string.ascii_uppercase, string.digits, "!@#$%^&*-_")
    chars = [secrets.choice(p) for p in pools] + [secrets.choice("".join(pools)) for _ in range(length - len(pools))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _temporary(password: str) -> dict:
    return {"type": "password", "value": password, "temporary": True}


async def create_user(actor: str, data: dict) -> UserCreatedOut:
    """Section 4: validate, create in Keycloak, map roles, invite, audit."""
    realm = data["realm"]
    check_realm(realm)
    resolved = await _resolve_roles(realm, data.get("roles", []))

    body = {
        "username": data["username"], "email": data.get("email"),
        "firstName": data.get("first_name"), "lastName": data.get("last_name"),
        "enabled": True, "groups": data.get("groups", []),
        "attributes": {"location_codes": data.get("location_codes", [])},
    }
    # Sent with the user, so a password the realm's policy refuses means no user is created.
    password = data.get("temporary_password") or (generate_password() if data.get("generate_temporary_password") else None)
    if password:
        body["credentials"] = [_temporary(password)]
    r = await keycloak.request("POST", f"/{realm}/users", json=body, expect=(201, 409))
    if r.status_code == 201:
        kc_id = r.headers["Location"].rsplit("/", 1)[1]
    else:  # already exists: re-running is safe, and an existing user's password is left alone
        password = None
        found = await keycloak.request("GET", f"/{realm}/users", params={"email": data.get("email", ""), "exact": "true"})
        if not found.json():
            raise RbacError("KEYCLOAK_CONFLICT", "Username or email already used by another user", 409)
        kc_id = found.json()[0]["id"]

    by_app: dict[str, tuple[dict, list[str]]] = {}
    for name, client in resolved:
        by_app.setdefault(client["id"], (client, []))[1].append(name)
    for client, names in by_app.values():
        await keycloak.add_client_roles(realm, kc_id, client["id"], await _kc_role_reps(realm, client, names))
    if data.get("send_invite", True) and not data.get("temporary_password") and not data.get("generate_temporary_password"):
        await keycloak.request("PUT", f"/{realm}/users/{kc_id}/execute-actions-email", json=["UPDATE_PASSWORD", "VERIFY_EMAIL"])

    audit(actor, "user.create", f"{realm}/{data['username']}", after={"keycloak_id": kc_id, "roles": [f"{c['clientId']}/{n}" for n, c in resolved]})
    generated = password if data.get("generate_temporary_password") else None
    return UserCreatedOut(**UserOut.of(await keycloak.get_user(realm, kc_id)).model_dump(), temporary_password=generated)


async def reset_password(actor: str, realm: str, user_id: str, password: str | None) -> dict:
    """Give an existing user a new temporary password, which they must change at their next login. The password is
    returned only when it was generated here."""
    check_realm(realm)
    user = await keycloak.get_user(realm, user_id)
    value = password or generate_password()
    await keycloak.request("PUT", f"/{realm}/users/{user_id}/reset-password", json=_temporary(value), expect=(204,))
    audit(actor, "user.password.reset", f"{realm}/{user.get('username')}")
    return {"id": user_id, "username": user.get("username"), "temporary_password": None if password else value}


async def set_status(actor: str, realm: str, user_id: str, enabled: bool) -> UserOut:
    before = await keycloak.get_user(realm, user_id)
    await keycloak.request("PUT", f"/{realm}/users/{user_id}", json={"enabled": enabled})
    audit(actor, "user.enable" if enabled else "user.disable", f"{realm}/{before.get('username')}", before={"enabled": before.get("enabled")}, after={"enabled": enabled})
    return UserOut.of(await keycloak.get_user(realm, user_id))


async def update_user(actor: str, realm: str, user_id: str, data: dict) -> UserOut:
    check_realm(realm)
    before = await keycloak.get_user(realm, user_id)
    rep = {**before}
    if data.get("email") is not None:
        rep["email"] = data["email"]
    if data.get("first_name") is not None:
        rep["firstName"] = data["first_name"]
    if data.get("last_name") is not None:
        rep["lastName"] = data["last_name"]
    if data.get("location_codes") is not None:
        rep["attributes"] = {**(before.get("attributes") or {}), "location_codes": data["location_codes"]}
    await keycloak.request("PUT", f"/{realm}/users/{user_id}", json=rep)
    audit(actor, "user.update", f"{realm}/{before.get('username')}", after={k: v for k, v in data.items() if v is not None})
    return UserOut.of(await keycloak.get_user(realm, user_id))


async def delete_user(actor: str, realm: str, user_id: str) -> dict:
    check_realm(realm)
    before = await keycloak.get_user(realm, user_id)
    await keycloak.request("DELETE", f"/{realm}/users/{user_id}", expect=(204, 404))
    audit(actor, "user.delete", f"{realm}/{before.get('username')}", before={"id": user_id})
    return {"id": user_id, "username": before.get("username"), "deleted": True}


async def assign_role(actor: str, realm: str, user_id: str, ref: dict, grant: bool) -> UserOut:
    user = await keycloak.get_user(realm, user_id)
    (name, client), = await _resolve_roles(realm, [ref])
    reps = await _kc_role_reps(realm, client, [name])
    if grant:
        await keycloak.add_client_roles(realm, user_id, client["id"], reps)
    else:
        await keycloak.request("DELETE", f"/{realm}/users/{user_id}/role-mappings/clients/{client['id']}", json=reps)
    audit(actor, "user.role.grant" if grant else "user.role.revoke", f"{realm}/{user.get('username')}", after={"role": f"{client['clientId']}/{name}"})
    return UserOut.of(user)


async def set_roles(actor: str, realm: str, user_id: str, clients: list[dict]) -> dict:
    """Make the user's roles in each listed application exactly `roles`: grant what is missing, revoke the rest.
    Every application and role is checked before anything is written, so a bad name changes nothing."""
    user = await keycloak.get_user(realm, user_id)
    plan: list[tuple[dict, list[dict], list[dict]]] = []
    for entry in clients:
        client = await get_app(realm, entry["client_id"])
        want = list(dict.fromkeys(entry["roles"]))
        wanted = await _kc_role_reps(realm, client, want)
        held = (await keycloak.request("GET", f"/{realm}/users/{user_id}/role-mappings/clients/{client['id']}")).json()
        held_names = {r["name"] for r in held}
        plan.append((client, [r for r in wanted if r["name"] not in held_names], [r for r in held if r["name"] not in want]))
    granted, revoked = [], []
    for client, add, remove in plan:
        if remove:
            await keycloak.request("DELETE", f"/{realm}/users/{user_id}/role-mappings/clients/{client['id']}", json=remove)
            revoked += [f"{client['clientId']}/{r['name']}" for r in remove]
        if add:
            await keycloak.add_client_roles(realm, user_id, client["id"], add)
            granted += [f"{client['clientId']}/{r['name']}" for r in add]
    audit(actor, "user.roles.set", f"{realm}/{user.get('username')}", after={"granted": granted, "revoked": revoked})
    return {"id": user_id, "granted": granted, "revoked": revoked}


async def users_holding(realm: str, client_id: str, role: str | None) -> list[dict]:
    """Keycloak users with `role` on the application, or with any of its roles when no role is given. Direct mappings,
    as the per-user role read shows them."""
    client = await get_app(realm, client_id)
    names = [role] if role else [r["name"] for r in await keycloak.list_client_roles(realm, client["id"])]
    found: dict[str, dict] = {}
    for name in names:
        first = 0
        while True:
            page = (await keycloak.request(
                "GET", f"/{realm}/clients/{client['id']}/roles/{name}/users", params={"first": first, "max": 200}, expect=(200, 404),
            )).json()
            if not isinstance(page, list):
                break
            found.update({u["id"]: u for u in page})
            if len(page) < 200:
                break
            first += 200
    return sorted(found.values(), key=lambda u: (u.get("username") or "").lower())
