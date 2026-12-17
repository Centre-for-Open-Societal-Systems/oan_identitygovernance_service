"""Calls to the IAM staff portal's `/applications/*` endpoints for registry applications."""

from datetime import datetime, timezone
from uuid import uuid4

import httpx

from app.config import Settings
from app.envelope import RbacError

_config = Settings.get_config(strict=False)


def _mnemonic(resource: str, action: str) -> str:
    return resource if action == "access" else f"{resource}:{action}"


def _split_mnemonic(mnemonic: str) -> tuple[str, str]:
    if ":" in mnemonic:
        resource, action = mnemonic.split(":", 1)
        return resource, action
    return mnemonic, "access"


_PAGE_SIZE = 200
_MAX_PAGES = 100


class RegistryAdapter:
    """Adapter over `staff-iam` (`/applications/*` OpenG2P envelope endpoints) for `"registry"` applications."""

    def __init__(self, client: dict, token: str) -> None:
        if not client.get("rootUrl"):
            raise RbacError("NO_ADMIN_API", f"Application {client['clientId']} has no admin API URL (root URL)", 409)
        self._client_id = client["clientId"]
        self._base_url = client["rootUrl"].rstrip("/")
        csrf = str(uuid4())
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
            },
            cookies={"X-CSRF-Token": csrf},
            timeout=_config.http_timeout,
        )
        self._app_id_cache: str | None = None

    async def __aenter__(self) -> "RegistryAdapter":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    async def _call(self, path: str, payload: dict, page: int | None = None) -> dict:
        """POST an OpenG2P envelope and return the whole response, since IAM reports a refusal inside a 200."""
        body = {
            "request_header": {
                "sender_app_mnemonic": "central-rbac",
                "sender_app_url": _config.public_url,
                "request_id": str(uuid4()),
                "request_timestamp": datetime.now(timezone.utc).isoformat(),
            },
            "request_body": {"request_payload": payload},
        }
        if page is not None:
            body["request_body"]["pagination_request"] = {"current_page": page, "page_size": _PAGE_SIZE}
        try:
            r = await self._http.post(path, json=body)
        except httpx.HTTPError as e:
            raise RbacError("SERVICE_UNREACHABLE", str(e), 502)
        if r.status_code >= 400:
            raise RbacError("SERVICE_ERROR", f"POST {path} -> {r.status_code}: {r.text[:300]}", 502)
        return r.json() if r.content else {}

    async def _post(self, path: str, payload: dict) -> list | dict | None:
        return ((await self._call(path, payload)).get("response_body") or {}).get("response_payload")

    async def _post_all(self, path: str, payload: dict) -> list[dict]:
        """Read every page of a list endpoint; IAM returns only its default page size when none is asked for."""
        rows: list[dict] = []
        seen: set[str] = set()
        for page in range(1, _MAX_PAGES + 1):
            body = (await self._call(path, payload, page)).get("response_body") or {}
            batch = self._rows(body.get("response_payload"))
            fresh = [r for r in batch if str(r.get("id")) not in seen]
            if not fresh:
                break
            seen.update(str(r.get("id")) for r in fresh)
            rows.extend(fresh)
            pages = (body.get("pagination_response") or {}).get("number_of_pages")
            if pages is not None and page >= pages:
                break
        return rows

    @staticmethod
    def _rows(payload: list | dict | None) -> list[dict]:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            return [payload]
        return []

    async def list_application_mnemonics(self) -> set[str]:
        """Return all application identifiers known to IAM."""
        apps = self._rows(await self._post("/applications/get_applications", {}))
        names: set[str] = set()
        for app in apps:
            for key in ("application_mnemonic", "mnemonic", "client_id", "name"):
                val = app.get(key)
                if isinstance(val, str) and val:
                    names.add(val)
        return names

    async def list_registry_applications(self) -> list[dict]:
        """Return active registry applications (those with `api_url` set) from IAM."""
        apps = self._rows(await self._post("/applications/get_applications", {}))
        return [
            app for app in apps
            if app.get("active", True) and app.get("api_url") and app.get("application_mnemonic")
        ]

    async def ensure_application(self, description: str | None = None) -> str:
        """Return the application's id in IAM, creating it via `create_application` if missing."""
        try:
            return await self._app_id()
        except RbacError as e:
            if e.code != "APP_NOT_FOUND":
                raise
        await self._post(
            "/applications/create_application",
            {
                "application_mnemonic": self._client_id,
                "application_description": description or self._client_id,
            },
        )
        self._app_id_cache = None
        return await self._app_id()

    async def update_application(self, description: str | None = None) -> None:
        """Update the application's metadata in IAM."""
        app_id = await self._app_id()
        payload: dict[str, str] = {"id": app_id, "application_mnemonic": self._client_id}
        if description is not None:
            payload["application_description"] = description
        await self._post("/applications/update_application", payload)

    async def delete_application(self) -> None:
        """Delete the application from IAM if present."""
        try:
            app_id = await self._app_id()
        except RbacError as e:
            if e.code == "APP_NOT_FOUND":
                return
            raise
        await self._post("/applications/delete_application", {"id": app_id})
        self._app_id_cache = None

    async def _app_id(self) -> str:
        if self._app_id_cache is not None:
            return self._app_id_cache
        apps = self._rows(await self._post("/applications/get_applications", {}))
        for app in apps:
            names = {app.get("application_mnemonic"), app.get("mnemonic"), app.get("client_id"), app.get("name")}
            if self._client_id in names and app.get("id") is not None:
                self._app_id_cache = str(app["id"])
                return self._app_id_cache
        raise RbacError("APP_NOT_FOUND", f"Registry application '{self._client_id}' not found in IAM", 404)

    async def _role_id(self, app_id: str, name: str) -> str | None:
        roles = await self._post_all("/applications/get_roles", {"application_id": app_id})
        for role in roles:
            if role.get("role_mnemonic") == name and role.get("id") is not None:
                return str(role["id"])
        return None

    async def create_role(self, name: str, description: str | None = None) -> None:
        app_id = await self._app_id()
        if await self._role_id(app_id, name) is None:
            await self._post(
                "/applications/create_role",
                {"application_id": app_id, "role_mnemonic": name, "role_description": description or name},
            )

    async def delete_role(self, name: str) -> None:
        app_id = await self._app_id()
        role_id = await self._role_id(app_id, name)
        if role_id is None:
            return
        mappings = await self._post_all(
            "/applications/get_role_permissions", {"application_id": app_id, "role_id": role_id}
        )
        for m in mappings:
            if m.get("id") is not None:
                await self._post("/applications/delete_role_permission", {"application_id": app_id, "id": str(m["id"])})
        await self._post("/applications/delete_role", {"application_id": app_id, "id": role_id})

    async def _permissions_by_id(self, app_id: str) -> dict[str, dict]:
        perms = await self._post_all("/applications/get_permissions", {"application_id": app_id})
        return {str(p["id"]): p for p in perms if p.get("id") is not None}

    async def list_permissions(self) -> dict:
        """All permissions defined in IAM for this registry application."""
        app_id = await self._app_id()
        perms = await self._post_all("/applications/get_permissions", {"application_id": app_id})
        seen: set[tuple[str, str]] = set()
        result: list[dict] = []
        for p in perms:
            mnemonic = p.get("permission_mnemonic")
            if not mnemonic:
                continue
            resource, action = _split_mnemonic(mnemonic)
            if (resource, action) not in seen:
                seen.add((resource, action))
                result.append({"resource": resource, "action": action, "permlevel": 0})
        return {"permissions": sorted(result, key=lambda x: (x["resource"], x["action"]))}

    async def get_permissions(self, name: str, doctype: str | None = None) -> list[dict]:
        app_id = await self._app_id()
        role_id = await self._role_id(app_id, name)
        if role_id is None:
            return []
        by_id = await self._permissions_by_id(app_id)
        mappings = await self._post_all(
            "/applications/get_role_permissions", {"application_id": app_id, "role_id": role_id}
        )
        result: list[dict] = []
        for m in mappings:
            mnemonic = m.get("permission_mnemonic")
            if not mnemonic and m.get("permission_id") is not None:
                perm = by_id.get(str(m["permission_id"]))
                mnemonic = perm.get("permission_mnemonic") if perm else None
            if not mnemonic:
                continue
            resource, action = _split_mnemonic(mnemonic)
            if doctype and resource != doctype:
                continue
            result.append({"resource": resource, "action": action, "permlevel": 0})
        return result

    async def set_permissions(self, name: str, pairs: list[dict]) -> None:
        app_id = await self._app_id()
        role_id = await self._role_id(app_id, name)
        if role_id is None:
            await self.create_role(name)
            role_id = await self._role_id(app_id, name)
            if role_id is None:
                raise RbacError("SERVICE_ERROR", f"Failed to resolve role '{name}' in IAM", 502)

        by_id = await self._permissions_by_id(app_id)
        id_by_mnemonic = {p["permission_mnemonic"]: pid for pid, p in by_id.items() if p.get("permission_mnemonic")}

        wanted_mnemonics = {_mnemonic(p["resource"], p["action"]) for p in pairs}
        for mnemonic in sorted(wanted_mnemonics):
            if mnemonic not in id_by_mnemonic:
                created = await self._post(
                    "/applications/create_permission",
                    {"application_id": app_id, "permission_mnemonic": mnemonic, "permission_description": mnemonic},
                )
                for permission in self._rows(created):
                    if permission.get("permission_mnemonic") == mnemonic and permission.get("id") is not None:
                        id_by_mnemonic[mnemonic] = str(permission["id"])
                        break
        if wanted_mnemonics - set(id_by_mnemonic):
            by_id = await self._permissions_by_id(app_id)
            id_by_mnemonic.update(
                {p["permission_mnemonic"]: pid for pid, p in by_id.items() if p.get("permission_mnemonic")}
            )
        unresolved = wanted_mnemonics - set(id_by_mnemonic)
        if unresolved:
            names = ", ".join(sorted(unresolved))
            raise RbacError("SERVICE_ERROR", f"Failed to resolve registry permissions in IAM: {names}", 502)

        mappings = await self._post_all(
            "/applications/get_role_permissions", {"application_id": app_id, "role_id": role_id}
        )
        current_by_mnemonic: dict[str, str] = {}
        for m in mappings:
            mnemonic = m.get("permission_mnemonic")
            if not mnemonic and m.get("permission_id") is not None:
                perm = by_id.get(str(m["permission_id"]))
                mnemonic = perm.get("permission_mnemonic") if perm else None
            if mnemonic and m.get("id") is not None:
                current_by_mnemonic[mnemonic] = str(m["id"])

        for mnemonic in sorted(set(current_by_mnemonic) - wanted_mnemonics):
            await self._post(
                "/applications/delete_role_permission",
                {"application_id": app_id, "id": current_by_mnemonic[mnemonic]},
            )
        for mnemonic in sorted(wanted_mnemonics - set(current_by_mnemonic)):
            await self._post(
                "/applications/create_role_permission",
                {"application_id": app_id, "role_id": role_id, "permission_id": id_by_mnemonic[mnemonic]},
            )
