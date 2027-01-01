# Service onboarding, seeding and discovery plan

Date: 2026-12-04. Environment looked at: QA (`qa.oanstaging.com`), realm `staff`, client `central-rbac`.

## 1. What went wrong

The Permissions tab of a managed service (a2c-service, grievance-service) failed with `GET /permissions -> 404`, then `-> 401 Authentication failed`. Four separate causes sat behind each other:

| Step | Symptom                                                            | Cause                                                                                                                                                              | Fix                                                                         | Status                                            |
| ---- | ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------- | ------------------------------------------------- |
| 1    | 404, empty body                                                    | `oan_a2c`'s committed `apisix/` had no `/v1/admin/*` routes (generated before they existed)                                                                        | Regenerated routes, added a "Generated files" drift check to CI             | PR #185 in `oan_a2c_service`, merged and deployed |
| 2    | 401 on a2c                                                         | a2c site had no login option accepting `azp = central-rbac`; the chart only seeds `agent` and `beneficiary`                                                        | Inserted an `rbac` row on the QA a2c site by hand. The chart still lacks it | Applied on QA; chart PR still to do               |
| 3    | 401 on a2c and grievance, log says `no roles for this application` | The operator had no client role on the service's Keycloak client                                                                                                   | Granted `OAN Administrator` on both clients to the operator in Keycloak     | Done by hand                                      |
| 4    | Same 401 after step 3                                              | The Frappe Role `OAN Administrator` did not exist on either site, and `granted_roles` drops roles that are not Frappe Roles. `develop` has no code that creates it | `ensure_central_admin_role()` run by hand on both QA sites; patch proposed  | Applied on QA; PR #44 in `oan_auth_service`       |

The 401 body is deliberately generic. The real reason is only in the pod log as `security.auth_failure` with a `reason` field. Read it with `kubectl logs` on a gunicorn pod.

## 2. How the pieces are coupled

The central RBAC service and a managed service depend on each other in both directions.

RBAC needs, for each service:

- the Keycloak client to exist, with a root URL (the admin API);
- the admin API reachable through the gateway;
- a login option on the service site (`key: rbac`, `client_id: central-rbac`, issuer = staff realm, `application` = the Keycloak client id);
- the operator to hold `OAN Administrator` on that client in Keycloak;
- a Frappe Role `OAN Administrator` with rules on `OAN IAM Service`, `Custom DocPerm`, `Role`, `User`, `User Permission` (endpoints use `require_rule`).

The service needs from RBAC:

- the `central-rbac` client in the staff realm (registered by hand today);
- its own admin client credentials, pushed with `PUT /v1/admin/credentials`, so it can mirror roles into Keycloak;
- operator rights on RBAC itself: `rbac-admin`, `rbac-operator`, `rbac-viewer` on `central-rbac`.

### Why `central-rbac` and not `staff-portal`

RBAC verifies `azp == central-rbac` (`app/auth.py`) and reads operator rights from `resource_access.central-rbac.roles`. It forwards the operator's own token to the service, so the service must accept that `azp`. A `staff-portal` token carries neither the RBAC roles nor the right `azp`. Logging in through staff IAM instead is possible later (`RBAC_IAM_ISSUER`), but needs a role-mapping change and does not remove the per-application role requirement.

### What links a component to an application

A single string, matched by name. There is no stored link.

- Registries (`openg2p-workspace/registry-platform`): `global.authClientId` (`<release>-staff-portal`) is the Keycloak client id, the IAM `application_mnemonic`, and the Staff Portal's `APPLICATION_MNEMONIC`. A post-install Job registers the tile and roles into IAM using the client's own credentials. A mismatch gives `[]` with a 200 and no error.
- Frappe services: the login option's `application` field, read as `client_roles[application]` and equal to the Keycloak client id. Example: a2c's `agent` row reads `oan-client` while RBAC manages `a2c-service`.

## 3. Bug found in onboarding order

`create_application` (`app/controllers/catalogue.py`) does this in order:

1. create the Keycloak client;
2. push credentials to the service (`PUT /v1/admin/credentials`) with the operator's token;
3. only then create `OAN Administrator` on the client and grant it to the operator.

At step 2 a brand-new client has no role for the operator, so the service answers 401 and the code deletes the client it just created. Onboarding a new service from scratch is therefore expected to fail. Existing clients where the operator already has the role work.

Also, seeded apps (`applications` in the chart values) are only written to `/data/applications.json`. They never get the client role, the grant or the credentials push, which is why a2c-service and grievance-service were half-registered.

## 4. Proposed design

Follow the registry pattern: declarative, idempotent, run from the chart on every install and upgrade.

### A. Service side (already the same pattern)

- The site-settings Job writes `OAN IAM Service` rows from `iamServices`. Add the `rbac` entry to a2c's list (grievance already has it), with `application: a2c-service`.
- `oan_auth_service` creates the Frappe Role and its rules on install and migrate (PR #44).

### B. RBAC side

"Seed" here means two things that already exist or are proposed:

- the existing seed: the chart's `applications` map (`staff/a2c-service: service`, ...) is written to `/data/applications.json` at startup if the file is absent. It only marks apps as managed; it touches nothing in Keycloak or the services.
- the proposed seed: an idempotent step over the same list that finishes the registration for each seeded service (client role, grant, credentials), so it ends up in the same state as an onboarded app.

1. Fix the order in `create_application`: create client, create `OAN Administrator`, grant it, then push credentials.
2. Add an idempotent seed for every entry in `applications` that is a `service`:
   - find or create the `OAN Administrator` client role;
   - grant it to the `central-rbac` service account and use that `client_credentials` token for the credentials push, so no human token is needed and the chicken-and-egg problem goes away;
   - grant it to the human admins (see open decisions).
     Run it as a post-install and post-upgrade hook, or at startup. Log and continue if Keycloak is unreachable.
3. Warn at startup when a managed client has no matching login option or IAM application, since a typo fails silently.

### C. Optional `client_id` (discovery)

Onboarding could take only the admin API URL. RBAC would read the application name from the service's `rbac` login option, then find or create the Keycloak client, create the role, grant it and push credentials.

- Needs a small unauthenticated read-only endpoint in `oan_auth_service`, for example `GET /v1/admin/application`, returning only that name. Without it the first call is rejected: the service refuses principals with no role under the application, and the client does not exist yet.
- Reads the `rbac` row specifically, not `agent`.
- Guards: only operator-initiated onboarding creates clients; reject a discovered name already owned by another managed app; keep it idempotent.
- Cannot derive: the admin API URL, who the admins are, and the trust bootstrap (the login option and Frappe role must already exist).

### D. Option: log operators in through staff IAM

Today operators log in directly with Keycloak as the `central-rbac` client (RBAC is its own backend-for-frontend: `/auth/login` -> Keycloak -> `/auth/callback` -> `rbac_access` cookie). The alternative is to log in through staff IAM, so the token and cookie (`X-Access-Token`) come from IAM like every other staff user's.

What it improves:

- The token's `azp` is `staff-portal`, which the `agent` login option on every service already accepts. The per-service `rbac` rows (`client_id: central-rbac`) would not be needed.
- One sign-in and one session for staff across the portals.
- The service already asks staff IAM for roles even for `central-rbac` tokens (the `rbac` row has `base_url` = staff IAM), so IAM stays the source of roles either way. Only who mints the token changes.

What it does not change:

- The operator still needs a client role on each service's Keycloak client, and the Frappe Role and rules must still exist. The "no roles for this application" check runs after the token is accepted, on any login path.
- The service must exist as an IAM application with the same mnemonic as its client id, otherwise IAM returns no roles for it (see section 2).

What RBAC needs before this can be switched on (support exists but is off and unverified: `RBAC_IAM_ISSUER`, `RBAC_IAM_CLIENT_ID`, `RBAC_IAM_COOKIE_NAME`):

1. Accept more than one `azp` per issuer. `app/auth.py` keys `_trusted` by issuer, and the staff IAM issuer is the same staff realm as the direct login. Setting `RBAC_IAM_ISSUER` would overwrite the `central-rbac` entry and break direct login, so the structure must hold a set of accepted `azp` values.
2. Confirm the IAM token carries `resource_access.central-rbac.roles`. `current_principal` reads that claim for every credential type. Keycloak normally includes a user's client roles in the access token, but this is unverified, and it depends on the client scope settings. If it does not, map from IAM's `client_roles` instead.
3. Verify the real cookie name and domain (`app/config.py` marks `iam_cookie_name` "TODO: confirm"), and that the RBAC API can read a cookie set by IAM (same parent domain, `Secure`, `SameSite`).
4. Send the UI through IAM for login and logout, and handle refresh. The IAM cookie path has no refresh in RBAC today.
5. Keep the CSRF rule for cookie writes (`X-Requested-With`, `Origin` allow-list), which applies to the IAM cookie as well.
6. Grant `rbac-admin`, `rbac-operator` and `rbac-viewer` to the right users in Keycloak, since IAM-issued tokens depend on those mappings being present.

Rollout: keep direct login working while the IAM route is verified on QA, then retire the `rbac` login option rows. Do not remove them first.

### E. Username and password login through the staff IAM (built)

Two ways to sign in, chosen by the UI's environment:

- `KEYCLOAK_CLIENT_ID` or `KEYCLOAK_CLIENT_SECRET` set: the UI does the password grant itself, as before.
- Both empty: the UI posts the credentials to `POST /auth/sso/login` on the RBAC service. The service scripts the staff IAM login the way `oan_da_app_services` does (`start_authentication_transaction`, Keycloak form, IAM callback, `X-Access-Token` cookie), checks the token and the operator's `rbac-*` roles, and returns the access token. The UI keeps it in its own httpOnly cookie. IAM gives no refresh token, so the session ends with the token.

Backend settings: `RBAC_SSO_IAM_URL`, `RBAC_SSO_PROVIDER_ID`, plus `RBAC_IAM_ISSUER` and `RBAC_IAM_CLIENT_ID` (`staff-portal`). `app/auth.py` now accepts several `azp` values per issuer, so the direct and IAM logins can share the staff realm. Still to verify on QA: the IAM token carries `resource_access.central-rbac.roles`, and each service's login option reads the application RBAC manages (plan item 4 may become a change to the `agent` row instead of a new `rbac` row).

### F. Decision: no service account, no `rbac-*` roles, no startup seed (built)

Operators act with their own Keycloak rights. Every Keycloak call uses the signed-in operator's token, so `central-rbac` has no admin identity of its own, and the three `rbac-admin`, `rbac-operator` and `rbac-viewer` roles are gone. The backend checks the operator's `realm-management` roles per route (`view-clients` or `manage-clients` for reads of applications and roles, `manage-clients` for writes, the same with `users` for users and grants), and Keycloak enforces them again. This replaces section 4B.2 and the seed: with no service account and no human at startup there is nothing to run it as, and seeded services are finished by onboarding them from the catalogue.

Consequences:

- Onboarding no longer hands the service any Keycloak credentials, and new clients get no service account. The service mirrors a role into Keycloak with the operator's own token (`oan_auth_service` uses the caller's bearer token when its login option has no admin client), so the operator needs `manage-clients` in the realm.
- Onboarding a service needs `manage-clients` and `manage-users`, because it also grants the operator the admin role.
- A token can only administer its own realm, so the UI's `central-rbac` client and the operator must be in the realm being managed. The client needs "Full scope allowed" so `realm-management` roles reach the token.

### G. Discovery of the client (built, replaces section C)

A service names its Keycloak client in its own login options. `oan_auth_service` now adds `application` to each entry of the existing public `GET /v1/auth/iam/providers`. RBAC reads the entry whose `key` equals the realm (`staff`), so each service needs one login option keyed by the realm name.

- `GET /applications/discover?admin_api_url=&realm=` returns `{realm, client_id}`.
- `POST /applications/create` takes `client_id` as optional for a service. When given, it must equal the discovered one (`CLIENT_ID_MISMATCH`); a service that does not report its client (older `oan_auth_service`) still onboards with a given `client_id`. Registries must give it (`CLIENT_ID_REQUIRED`).
- The outbound call is to an operator-supplied URL: https only (http for localhost), fixed path, no redirects, timeout, 64 KB cap, and it needs `manage-clients`.
- The UI still asks for the Client ID in the first step of the wizard; it should call discover after the URL and fill it in.

## 5. Build order

1. Reorder `create_application`.
2. Seed step for existing apps.
3. Discovery endpoint in `oan_auth_service`, then make `client_id` optional.
4. Chart PR adding the `rbac` entry to a2c's `iamServices`.
5. Startup mismatch warning.
6. Optional: staff IAM login (section 4D), starting with accepting several `azp` values per issuer and verifying the IAM token claims on QA.

## 6. Open decisions

- Who gets `OAN Administrator` on seeded services: users holding `rbac-admin` on `central-rbac`, a configured list (for example `RBAC_SEED_ADMIN_USERS`), or only the service account.
- Where the seed runs: app startup (next to the existing `applications.json` seed) or a separate Helm Job.
- Whether to expose the unauthenticated discovery endpoint, or keep `client_id` required for brand-new apps.
- Whether and when to move operator login to staff IAM (section 4D): keep direct login as the default, offer IAM as an option, or switch fully.

## 7. Changes made so far

- `oan_a2c_service` PR #185: regenerated `apisix/`, "Generated files" workflow, warning in `ci/deploy-gateway.sh`.
- `oan_identitygovernance_service` PR #30: rename `ci/deploy-helm-dev.sh` to `ci/deploy-helm.sh`, fix its header and rollout check.
- `oan_auth_service` PR #44: create `OAN Administrator` on install and migrate.
- QA by hand: `rbac` login option row on the a2c site; Frappe Role `OAN Administrator` and its rules on the a2c and grievance sites. `rbac.admin` was given `OAN Administrator` on both clients in Keycloak.

## 8. Known gaps

- `ci/deploy-gateway.sh` in `oan_a2c` runs `git diff --exit-code -- apisix/` when the generator is importable; the committed Helm templates carry a `tpl` patch the generator does not emit, so that check would fail. The new GitHub workflow reapplies the patch before diffing.
- The README says `central-rbac` is in realm `master`; QA and the chart use realm `staff`. The `rbac` row's issuer must match the token's `iss` exactly.
- da-registry-staff-portal returned `AUT-403` on `POST /applications/...`; the message was cut off in the screenshot. Likely the operator lacks the IAM admin role on the registry. Not investigated.
