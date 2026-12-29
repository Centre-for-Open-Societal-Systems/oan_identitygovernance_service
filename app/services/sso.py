"""Scripted Keycloak login through the staff IAM, with no browser (the same steps as the DA services backend):

1. POST the IAM `start_authentication_transaction` and read the Keycloak authorization URL.
2. GET that URL and read the login form action.
3. POST the username and password to the form; Keycloak answers 302 to the IAM callback.
4. GET the callback; IAM sets the `X-Access-Token` cookie, which is the access token.
"""

import re
from urllib.parse import urljoin

import httpx

from app.config import Settings
from app.envelope import RbacError

_config = Settings.get_config(strict=False)

_FORM_ID = re.compile(
    r"<form\b[^>]*\bid=[\"']kc-form-login[\"'][^>]*action=[\"']([^\"']+)[\"']", re.IGNORECASE
)
_FORM_ACTION = re.compile(r"action=[\"']([^\"']+)[\"']", re.IGNORECASE)
_COOKIE_VALUE = re.compile(r"^[^=]+=([^;]*)")


def enabled() -> bool:
    return bool(
        _config.sso_iam_url and _config.sso_provider_id and _config.iam_issuer and _config.iam_client_id
    )


def _cookie(headers: list[str], name: str) -> str | None:
    """Last non-empty value of `{prefix}{name}`, falling back to bare `name`."""
    names = [
        n.lower() + "="
        for n in ((_config.sso_cookie_prefix + name,) if _config.sso_cookie_prefix else ()) + (name,)
    ]
    found = None
    for header in headers:
        header = header.strip()
        if any(header.lower().startswith(n) for n in names):
            match = _COOKIE_VALUE.match(header)
            if match and (value := match.group(1).strip().strip('"')):
                found = value
    return found


async def _send(c: httpx.AsyncClient, method: str, url: str, what: str, **kw) -> httpx.Response:
    try:
        return await c.request(method, url, **kw)
    except httpx.HTTPError as e:
        raise RbacError("SSO_UNAVAILABLE", f"{what} is unreachable: {e!r}", 503)


async def login(username: str, password: str) -> str:
    """The staff IAM access token for these credentials. Raises 401 INVALID_CREDENTIALS on a wrong password."""
    if not enabled():
        raise RbacError("SSO_DISABLED", "Staff IAM sign-in is not configured", 404)
    base = _config.sso_iam_url.rstrip("/")
    async with httpx.AsyncClient(timeout=_config.http_timeout) as c:
        started = await _send(
            c,
            "POST",
            f"{base}/auth/start_authentication_transaction",
            "IAM",
            params={
                "id": _config.sso_provider_id,
                "redirect_uri": _config.sso_return_url or _config.public_url,
            },
        )
        redirect_url = (started.json() if started.status_code == 200 else {}).get("redirectUrl")
        if not redirect_url:
            raise RbacError(
                "SSO_UNAVAILABLE", f"IAM start_authentication_transaction answered {started.status_code}", 502
            )

        page = await _send(c, "GET", redirect_url, "Keycloak login page", follow_redirects=True)
        if page.status_code >= 400:
            raise RbacError("SSO_UNAVAILABLE", f"Keycloak login page answered {page.status_code}", 502)
        match = _FORM_ID.search(page.text) or _FORM_ACTION.search(page.text)
        if not match:
            raise RbacError("SSO_UNAVAILABLE", "Keycloak login form had no action URL", 502)
        action = urljoin(str(page.url), match.group(1).replace("&amp;", "&"))

        # A 200 means Keycloak re-rendered the form: wrong credentials.
        signed = await _send(
            c,
            "POST",
            action,
            "Keycloak sign-in",
            data={"username": username, "password": password, "credentialId": ""},
        )
        if signed.status_code >= 500:
            raise RbacError("SSO_UNAVAILABLE", f"Keycloak sign-in answered {signed.status_code}", 502)
        callback = signed.headers.get("location")
        if signed.status_code not in (302, 303) or not callback:
            raise RbacError("INVALID_CREDENTIALS", "Invalid username or password", 401)

        done = await _send(c, "GET", urljoin(action, callback), "IAM callback")
        if done.status_code not in (200, 302, 303, 307):
            raise RbacError("SSO_UNAVAILABLE", f"IAM callback answered {done.status_code}", 502)
        token = _cookie(done.headers.get_list("set-cookie"), "X-Access-Token")
        if not token:
            raise RbacError("SSO_UNAVAILABLE", "IAM callback did not set an access token", 502)
        return token
