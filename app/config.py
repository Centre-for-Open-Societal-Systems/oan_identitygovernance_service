from openg2p_fastapi_common.config import Settings as BaseSettings
from pydantic_settings import SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="rbac_", env_file=".env", extra="allow", env_nested_delimiter="__"
    )

    openapi_title: str = "Central RBAC"
    openapi_description: str = (
        "Central role and user governance over Keycloak and managed services."
    )

    keycloak_url: str = "http://localhost:8080"
    keycloak_client_id: str = "central-rbac"
    keycloak_client_secret: str = ""
    # Direct login (backend-for-frontend): the confidential central-rbac client in staff,
    # same client id/secret as the service account above.
    auth_realm: str = "staff"
    auth_client_id: str = "central-rbac"
    public_url: str = "http://localhost:8000"  # externally visible base of this API (for the OIDC redirect_uri)
    post_login_url: str = "/"  # where the browser lands after login
    cookie_secure: bool = True  # set false only for plain-http local dev
    cookie_domain: str | None = None
    # Frontend origins live in `cors_allow_origins` (library setting); also checked on cookie-authenticated writes.
    # Optional second credential: access token cookie issued by the staff IAM.
    iam_issuer: str = (
        ""  # e.g. https://keycloak.<domain>/realms/staff (exact, as in the token iss)
    )
    iam_client_id: str = ""  # token azp must equal this
    iam_cookie_name: str = "X-Access-Token"  # TODO: confirm against the IAM service
    # Staff IAM sign-in with a username and password (POST /auth/sso/login): this service runs the Keycloak login through
    # the staff IAM API, as the DA services backend does. Needs `iam_issuer` and `iam_client_id` (staff-portal) too.
    sso_iam_url: str = ""  # base URL of the staff IAM API, as in the services' login option (`base_url`)
    sso_provider_id: str = ""  # IAM login provider id passed to /auth/start_authentication_transaction
    sso_return_url: str = ""  # IAM's post-login redirect target; never followed. Defaults to `public_url`
    sso_cookie_prefix: str = ""  # prefix IAM puts on its X-Access-Token cookie, if any
    http_timeout: float = 15.0
    # Realms whose clients and users RBAC manages; the service account needs realm-management roles in each.
    managed_realms: list[str] = ["staff"]
    # Applications that are registries (IAM staff portal contract), as "realm/client_id". Every other application is a service.
    registry_applications: list[str] = []
    # Path to the JSON config file storing "<realm>/<client_id>": "service" | "registry".
    applications_config_path: str = "applications.json"
    # OpenG2P Audit Manager: audit entries are also sent there when enabled and the URL is set.
    audit_enabled: bool = True
    audit_manager_url: str | None = None
    audit_timeout_seconds: float = 2.0
    audit_source: str = "/openg2p/central-rbac"
    audit_module: str = "central-rbac"
