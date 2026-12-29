# oan_identitygovernance_service (central-rbac)

FastAPI control plane that onboards applications, roles and users across Keycloak and managed services.
Design: `docs/central-rbac-system-design.md`. Earlier Frappe-based sections of `PLAN.md` are superseded.

## Run

    uv venv && uv pip install -e .
    cp .env.example .env   # set RBAC_DB_* and RBAC_KEYCLOAK_* values
    uv run python -m app.main run      # or: uv run uvicorn app.main:app --reload

Built on `openg2p-fastapi-common` (app setup, config, JSON logging, DB engine, base models, `/ping` health).
Settings use the `RBAC_` prefix (`.env.example`). Tables are created on startup and by `python -m app.main migrate`
(Postgres only). Alembic comes next.

## Login

Direct (A2C-style, backend-for-frontend): `central-rbac` is a confidential client in realm `master`.
Register `${RBAC_PUBLIC_URL}/auth/callback` as its redirect URI. Flow: browser -> `GET /auth/login` -> Keycloak ->
`GET /auth/callback` (backend exchanges the code with the client secret, PKCE) -> httpOnly cookies
`rbac_access` / `rbac_refresh` -> redirect to `RBAC_POST_LOGIN_URL`. Also `POST /auth/refresh`, `POST /auth/logout`, `GET /auth/me`.

Accepted credentials per call: `Authorization: Bearer`, the `rbac_access` cookie, or (when `RBAC_IAM_ISSUER` is set)
the staff IAM access-token cookie. Cookie-authenticated writes must send `X-Requested-With: central-rbac` and an
`Origin` in `RBAC_CORS_ALLOW_ORIGINS`. Cookie name and role claim shape for the IAM route are unverified.

## Operator rights

There are no RBAC-specific roles. An operator may do what their own Keycloak `realm-management` client roles allow: `view-clients` / `manage-clients` for applications and roles, `view-users` / `manage-users` for users and grants (a `manage-*` role also allows viewing). Every Keycloak call is made with the operator's own token, so Keycloak enforces the same roles again. The `central-rbac` client must have "Full scope allowed" on, so these roles reach the token.

## Implemented (design section)

RBAC keeps no state of its own beyond an audit log. Keycloak and the services are the sources of truth.

- Managed realms: the `RBAC_MANAGED_REALMS` setting.
- Applications (3.1): one Keycloak client per service, marked with the client attribute `rbac.managed`, its root URL
  the service's admin API (e.g. `https://grievance-service.<domain>/v1/admin`). Registering creates the client or takes
  over an existing one, returns its secret once and grants `OAN Administrator` on it to the operator.
- Roles (3.2): the client's roles, listed live; created and deleted through the service admin API with the operator's
  token, the service writing the Keycloak client role.
- Permissions (3.3): read and written live in the service, which decides what may be granted.
- Users create / bulk / enable / disable / grant / revoke (4), roles named by `{client_id, name}`.
- Audit log on every write: the only table.

## Not yet

Drift report (6), service-to-RBAC role reports (3.4), Alembic.

## Deploy

The public host is routed by APISIX (oan_dev): the chart `apisix/k8s` holds the ApisixRoute, values in
`helm/environments/dev/oan-identitygovernance-gateway.yaml`, installed by `ci/deploy-gateway.sh` (Jenkins stage
`develop → gateway (apisix)`), packaged and published to oan-helm like the app chart.

Helm chart: `helm/oan-identitygovernance-service`; dev values: `helm/environments/dev/`.

UAT (ATI's oan-cluster): Jenkins on `main` gives the build tested on staging the version `<version>-rc.<build>` and opens
the oan-helm pull request that releases it. After it is merged, an operator runs oan-helm's
`environments/ati/install/identitygovernance.sh`, which installs the service and its route chart (values:
`helm/environments/uat/` here). Merge `staging` into `main` with a merge commit, not squash.
