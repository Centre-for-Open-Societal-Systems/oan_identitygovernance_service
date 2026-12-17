from typing import Literal

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.services.common import app_kind

AppKind = Literal["service", "registry"]


class SsoLoginIn(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)


class ApplicationIn(BaseModel):
    realm: str
    # The Keycloak clientId, one per service. For a service it may be left out: it is then read from the service's
    # login option keyed by `realm` (see ServiceAdapter discovery). Registries must give it.
    client_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]+$")
    description: str | None = None  # stored on the Keycloak client
    admin_api_url: str  # the service's or registry's admin API URL; stored as the client's root URL
    backend_url: str | None = None  # metadata only; stored as the client's admin URL
    frontend_url: str | None = None  # metadata only; stored as the client's home URL
    kind: AppKind = "service"


class ApplicationUpdateIn(BaseModel):
    description: str | None = None
    admin_api_url: str | None = None
    backend_url: str | None = None
    frontend_url: str | None = None


class RoleIn(BaseModel):
    name: str
    description: str | None = None


class RoleRef(BaseModel):
    """A role is the Keycloak client role `name` of application `client_id`, in the user's realm."""

    client_id: str
    name: str


class PermissionPair(BaseModel):
    resource: str
    action: str
    permlevel: int = 0


class RolePermissionsIn(BaseModel):
    permissions: list[PermissionPair]


class UserIn(BaseModel):
    realm: str
    username: str
    email: EmailStr | None = None
    first_name: str | None = None
    last_name: str | None = None
    groups: list[str] = []
    location_codes: list[str] = []
    roles: list[RoleRef] = []
    send_invite: bool = True
    # A password the user must change at first login. Set one, or ask for a generated one (returned once, never stored).
    # Either replaces the invite email, which only goes out when neither is given and `send_invite` is true.
    temporary_password: str | None = Field(default=None, min_length=8)
    generate_temporary_password: bool = False

    @model_validator(mode="after")
    def _one_password(self):
        if self.temporary_password and self.generate_temporary_password:
            raise ValueError("Give temporary_password or generate_temporary_password, not both")
        return self


class PasswordResetIn(BaseModel):
    """Leave `password` empty to have one generated."""
    password: str | None = Field(default=None, min_length=8)


class BulkUsersIn(BaseModel):
    users: list[UserIn]


class UserUpdateIn(BaseModel):
    email: EmailStr | None = None
    first_name: str | None = None
    last_name: str | None = None
    location_codes: list[str] | None = None


class RoleAssignIn(RoleRef):
    pass


class ClientRolesIn(BaseModel):
    client_id: str
    roles: list[str]


class UserRolesSetIn(BaseModel):
    """The roles the user should hold in each listed application; applications not listed are left as they are."""

    clients: list[ClientRolesIn]


class ApplicationOut(BaseModel):
    """The application's Keycloak client, read live."""

    realm: str
    client_id: str
    admin_api_url: str | None
    backend_url: str | None = None
    frontend_url: str | None = None
    description: str | None
    enabled: bool
    kind: AppKind = "service"  # "service" or "registry", from applications.json or `registry_applications`

    @classmethod
    def of(cls, realm: str, client: dict):
        return cls(
            kind=app_kind(realm, client["clientId"]),
            realm=realm, client_id=client["clientId"], admin_api_url=client.get("rootUrl") or None,
            backend_url=client.get("adminUrl") or None, frontend_url=client.get("baseUrl") or None,
            description=client.get("description") or None, enabled=client.get("enabled", True),
        )


class UnregisteredApplicationOut(BaseModel):
    """A Keycloak client not yet managed by central RBAC."""

    realm: str
    client_id: str
    admin_api_url: str | None = None
    description: str | None = None
    enabled: bool = True
    suggested_kind: AppKind | None = None


class SyncRegistriesIn(BaseModel):
    admin_api_url: str
    realm: str | None = None


class SyncRegistriesOut(BaseModel):
    synced: list[ApplicationOut]
    already_managed: list[str]
    skipped: list[str]


class RoleOut(BaseModel):
    """A client role of the application's Keycloak client, read live."""

    client_id: str
    name: str
    description: str | None


class UserOut(BaseModel):
    id: str
    username: str | None
    email: str | None
    first_name: str | None
    last_name: str | None
    enabled: bool
    location_codes: list[str]

    @classmethod
    def of(cls, rep: dict):
        """From a Keycloak user representation."""
        return cls(
            id=rep["id"], username=rep.get("username"), email=rep.get("email"),
            first_name=rep.get("firstName"), last_name=rep.get("lastName"), enabled=rep.get("enabled", True),
            location_codes=(rep.get("attributes") or {}).get("location_codes", []),
        )


class UserCreatedOut(UserOut):
    temporary_password: str | None = None  # only when one was generated; shown once


class GroupIn(BaseModel):
    realm: str
    name: str = Field(min_length=1)
    parent_id: str | None = None  # create it under this group instead of at the top


class GroupUpdateIn(BaseModel):
    name: str = Field(min_length=1)


class GroupMemberIn(BaseModel):
    user_id: str


class GroupOut(BaseModel):
    id: str
    name: str
    path: str | None = None
    sub_groups: list["GroupOut"] = []

    @classmethod
    def of(cls, rep: dict):
        """From a Keycloak group representation."""
        return cls(
            id=rep["id"], name=rep["name"], path=rep.get("path"),
            sub_groups=[cls.of(g) for g in rep.get("subGroups") or []],
        )
